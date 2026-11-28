# Backup & Rollback

## What to back up

Primary: `~/.codex/config.toml` (0600, user config — the only file we edit).

Optional but cheap:

- `~/.codex/auth.json` (if present — do NOT print contents; it holds credentials)
- `~/.codex/config.json` (legacy; leave alone)

Do **not** back up the sqlite DBs, rollouts, or logs — we never touch them.

## Backup procedure

```bash
TS=$(date +%Y%m%d-%H%M%S)
cp -p ~/.codex/config.toml ~/.codex/config.toml.bak-$TS
ls -la ~/.codex/config.toml.bak-$TS
```

`-p` preserves mode/timestamps. Verify the copy is non-empty and byte-identical:

```bash
cmp ~/.codex/config.toml ~/.codex/config.toml.bak-$TS && echo identical
```

Record the pre-change state for reference:

```bash
codex doctor 2>&1 | grep -iE "^      model|default model provider|wire API"
```

## Rollback

```bash
cp -p ~/.codex/config.toml.bak-<TS> ~/.codex/config.toml
chmod 600 ~/.codex/config.toml
codex doctor    # confirm model/provider restored
```

If `OPENAI_API_KEY` was newly introduced and should be removed, unset it in the
shell profile where it was added. If it pre-existed, leave it.

## Verify rollback succeeded

`codex doctor` must show the original `model` and `default model provider`, and
`config.toml parse ok`. Then `codex exec --skip-git-repo-check "say hi"`.

## Failure modes & recovery

| Symptom                                     | Cause                                    | Fix                              |
| ------------------------------------------- | ---------------------------------------- | -------------------------------- |
| `config could not be loaded / invalid data` | bad TOML or bad `wire_api`               | restore backup                   |
| Codex still hits OpenAI                     | provider keys in project layer (ignored) | move to `~/.codex/config.toml`   |
| 404 / 405 from proxy                        | wrong `base_url` suffix                  | ensure `/v1` present             |
| 401 from proxy                              | key not exported                         | `export OPENAI_API_KEY=...`      |
| Model unavailable                           | `model` not served by proxy              | set `model` to a proxy-served id |

## TOML preservation rules

- Surgical edits only; never reformat the whole file.
- Preserve comments, key order, `[projects.*]`, `[tui*]`, `[notice.*]`, other providers.
- Insert new `[model_providers.<id>]` as a distinct table; do not nest inside another.
- Keep 0600 perms.
