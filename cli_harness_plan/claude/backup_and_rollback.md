# Backup & rollback — Claude Code configuration

## What actually needs protecting

Only two files carry Atlas-relevant state:

| File                      | Why                                             | Risk if lost                                                                |
| ------------------------- | ----------------------------------------------- | --------------------------------------------------------------------------- |
| `~/.claude/settings.json` | the file we edit                                | prefs, permissions, hooks, plugins config gone                              |
| `~/.claude.json`          | account, MCP servers, project trust, UI toggles | MCP servers + trust decisions gone; **corruption is fatal for `claude -p`** |

Everything else under `~/.claude/` is either regenerable cache or data we are not touching.

## Backup

```bash
ts=$(date +%Y%m%d_%H%M%S)
mkdir -p ~/.claude/backups/atlas-$ts
cp -a ~/.claude/settings.json ~/.claude/backups/atlas-$ts/settings.json
cp -a ~/.claude.json         ~/.claude/backups/atlas-$ts/claude.json
cp -a ~/.claude/settings.local.json ~/.claude/backups/atlas-$ts/ 2>/dev/null || true
[ -f /root/atlas/.claude/settings.local.json ] && \
  cp -a /root/atlas/.claude/settings.local.json ~/.claude/backups/atlas-$ts/project-settings.local.json
echo "$ts" > /tmp/atlas-claude-backup-ts
ls -la ~/.claude/backups/atlas-$ts
```

Verify the copies parse before trusting them:

```bash
python3 -c "import json;[json.load(open(f)) for f in __import__('glob').glob('$HOME/.claude/backups/atlas-*/settings.json')];print('ok')"
```

Notes (CONFIRMED):

- Claude Code already keeps its **own** rolling backups of `~/.claude.json` in `~/.claude/backups/.claude.json.backup.<epoch-ms>`, five newest, plus any it could not parse. Live on this box: 5 such files. These are a safety net, not a substitute for an explicit copy — they rotate out.
- A corrupt `~/.claude.json` is copied to `~/.claude/backups/.claude.json.corrupted.<timestamp>` and, interactively, Claude Code offers to restore or reset. In `-p` it just exits.
- Do **not** rely on `~/.claude/settings.json.bak-*` naming inside `~/.claude/` — that dir is swept by `cleanupPeriodDays` for some subpaths, and the existing `settings.json.bak.*` files there are from earlier manual edits. A dedicated `backups/atlas-<ts>/` dir keeps ours findable.

## Rollback

```bash
ts=$(cat /tmp/atlas-claude-backup-ts)
cp -a ~/.claude/backups/atlas-$ts/settings.json ~/.claude/settings.json
cp -a ~/.claude/backups/atlas-$ts/claude.json    ~/.claude.json
# optional:
cp -a ~/.claude/backups/atlas-$ts/settings.local.json ~/.claude/settings.local.json
```

Then restart `claude` (shell env is startup-only; settings `env` re-applies but a relaunch is unambiguous).

Verify:

```bash
claude auth status --text
claude doctor
python3 -c "import json;d=json.load(open('$HOME/.claude/settings.json'));print(d['env'])"
```

## Surgical rollback (undo only Atlas, keep everything else)

If you would rather not restore a whole file:

```python
import json, os, pathlib
p = pathlib.Path(os.path.expanduser("~/.claude/settings.json"))
d = json.loads(p.read_text())
env = d.get("env", {})
env.pop("ANTHROPIC_BASE_URL", None)
env.pop("ANTHROPIC_AUTH_TOKEN", None)
if not env:
    d.pop("env", None)
p.write_text(json.dumps(d, indent=2) + "\n")
```

Caveat: this removes the keys entirely rather than restoring their previous values. On this machine the previous values were `http://127.0.0.1:8788` and `atlas_sk-or`, so prefer the file restore if you want the exact prior state.

## Failure modes and what to do

| Symptom                                             | Cause                                                                                       | Fix                                                                                                                             |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `Settings Error` dialog at startup                  | invalid JSON or schema-rejected value in user/project/local file                            | fix the file, or restore the backup; the dialog offers to fix with Claude's help, exit, or continue without the broken settings |
| `Settings Warning`, some entries missing            | individual bad entries (malformed permission rule, unknown hook event)                      | the rest of the file stays in effect; `claude doctor` lists what was skipped                                                    |
| `Configuration error in ~/.claude.json`, `-p` exits | unparseable `~/.claude.json`                                                                | restore from `~/.claude/backups/.claude.json.backup.*` or your atlas copy                                                       |
| Change had no effect                                | a higher-precedence file sets the same key — most often `<cwd>/.claude/settings.local.json` | `claude doctor`, then `/status` for which files loaded                                                                          |
| Change lost in new sessions                         | `~/.claude/settings.json` not writable (generated / read-only link)                         | write the value in whatever generates the file                                                                                  |

`-p` behaviour, CONFIRMED: no dialogs; broken user/project/local files are skipped (with a stderr note listing path, key, and reason) and the run continues. Managed settings are still enforced.

## What is safe to delete

If a test dirties state, `claude purge <path>` removes one project's transcripts, auto memory, tasks, debug, file-history, its `history.jsonl` lines, and its `~/.claude.json` entry. It prints a plan and asks for confirmation; `--dry-run` previews, `--yes` skips the prompt, `--all` does every project. It deliberately leaves `shell-snapshots/` and `backups/`.

Never delete: `~/.claude.json`, `~/.claude/settings.json`, `~/.claude/plugins/`, `~/.claude/.credentials.json`.
