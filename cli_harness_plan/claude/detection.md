# Detection — is Claude Code installed, and where is its config?

All commands below are read-only. **CONFIRMED** on this machine unless noted.

## 1. Is the binary there?

```bash
command -v claude            # → /root/.local/bin/claude
claude --version             # → 2.1.332 (Claude Code)
```

`claude --version` and `--help` are the only invocations that do **not** create `~/.claude.json` (CONFIRMED, claude-directory). Safe to probe.

## 2. Which install method?

Three shapes exist; check all three, because npm-only detection gives a false negative on native installs.

```bash
# native installer (this box)
ls -l "$(command -v claude)"                       # symlink → ~/.local/share/claude/versions/<ver>
ls ~/.local/share/claude/versions/                 # one file per installed version
python3 -c "import json;print(json.load(open('$HOME/.claude.json'))['installMethod'])"

# npm global
npm ls -g --depth=0 2>/dev/null | grep -i claude-code

# legacy local npm install
ls ~/.claude/local 2>/dev/null
```

**Live result here:** `installMethod = native`; `/root/.local/bin/claude` → `/root/.local/share/claude/versions/2.1.332` (ELF, 402 MB); versions dir holds `2.1.330`, `2.1.331`, `2.1.332`; npm global has **no** `@anthropic-ai/claude-code`.

Windows equivalents (ASSUMED, not tested here): `%USERPROFILE%\.local\bin\claude.exe` for native, `%APPDATA%\npm\node_modules\@anthropic-ai\claude-code` for npm.

## 3. Authoritative health + config check

```bash
claude doctor
```

Read-only, starts no session, reads settings files in the current directory **without a trust prompt** (CONFIRMED, `claude --help`). Live output on this box:

```
Running: native (2.1.332)
Commit: f2426755e0f1
Platform: linux-x64
Path: /root/.local/share/claude/versions/2.1.332
Config install method: native
Search: OK (bundled)
Auto-updates: enabled
Auto-update channel: latest
Managed settings (remote): not fetched — not available with a custom ANTHROPIC_BASE_URL
Organization policy: not fetched with a custom ANTHROPIC_BASE_URL

API connectivity
- API (custom host): answered HTTP 404 in 76 ms
- ANTHROPIC_BASE_URL: set to a custom host · NODE_EXTRA_CA_CERTS: not set · CLAUDE_CODE_CLIENT_CERT: not set

Remote Control
... Not connected to the Anthropic API (api.anthropic.com) ...

No installation issues found.
```

Exit code 0. `API (custom host): answered HTTP 404` is the success signal — the proxy answered.

## 4. Which config dir is actually in use?

```bash
claude auth status --text
# Auth token: ANTHROPIC_AUTH_TOKEN
# Anthropic base URL: http://127.0.0.1:8788

claude auth status        # JSON; has `configDirectory` (v2.1.268+) and
                          # `authMethod` ∈ none|claude.ai|oauth_token|api_key|
                          #                            api_key_helper|third_party
```

`auth status --text` is the single best one-shot probe: it names the config directory, the credential source, and the base URL. Exit 0 = logged in / credentialed, 1 = not.

## 5. Which settings files exist?

```bash
for f in /etc/claude-code/managed-settings.json \
         "$HOME/.claude/settings.json" \
         "$PWD/.claude/settings.json" \
         "$PWD/.claude/settings.local.json" \
         "$HOME/.claude.json"; do
  [ -e "$f" ] && echo "PRESENT $f" || echo "absent  $f"
done
```

In-session the equivalent is `/status` → the `Setting sources` line, which lists each file loaded (`User settings`, `Project local settings`, …) and names the managed source in parentheses when one applies.

`claude doctor` additionally lists **rejected** entries (invalid JSON, bad values) — `/status` does not.

## 6. What is in the environment right now?

```bash
env | grep -E '^(ANTHROPIC|CLAUDE)_' | sed 's/=.*/=<set>/'
```

Live on this box: `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` are both set (inherited from the settings `env` block by the child process), plus Claude Code's own `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_PID`, `CLAUDE_EFFORT`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_EXECPATH`, `CLAUDE_CODE_MESSAGING_SOCKET`, `CLAUDE_CODE_MESSAGING_TOKEN`.

Two things worth ruling out before blaming config:

- `ANTHROPIC_API_KEY` exported in a shell profile → silently outranks subscription (and needs a cached approval).
- `CLAUDE_CODE_USE_BEDROCK` / `_VERTEX` / `_FOUNDRY` → outranks **everything** in the auth list. Clear with `""` in the `env` block if a stale profile sets one (CONFIRMED: empty string is treated as unset for provider selection).

## 7. Recommended detection routine for the harness

```bash
set -e
command -v claude >/dev/null || { echo "claude: NOT INSTALLED"; exit 1; }
claude --version
claude doctor            # install + settings + connectivity in one shot
claude auth status --text # config dir + credential source + base URL
python3 - <<'PY'
import json,os,pathlib
p=pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude")))/"settings.json"
print("settings:", p, "exists:", p.exists())
if p.exists():
    d=json.loads(p.read_text())
    print("env keys:", sorted(d.get("env",{})))
    print("top-level keys:", len(d))
PY
```

Parse `claude auth status` (JSON) rather than the text form when you need machine-readable output.
