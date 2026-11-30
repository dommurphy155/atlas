# Agent Integrations — Claude Code / Codex / Hermes

All three support non-interactive/streaming invocation (verified on the dev
box). Install/configure is **already solved** by `atlas/bin/harness/*` — this
doc covers _execution_ for Chat.

## Claude Code (`claude`)

- Headless stream: `claude -p "<prompt>" --output-format stream-json --verbose`
  → newline-delimited JSON events on stdout. CONFIRMED via `claude --help`
  ("--output-format=stream-json").
- Session id: printed with `--print`; resume with `claude --resume <id>` or
  `-c/--continue` for the most recent. `--session-id` lets us pin one.
- Auth: routes through Atlas because `atlas setup claude` sets
  `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` in `~/.claude/settings.json`.
- **Integration:** spawn per turn; keep the session id to continue. Streaming
  parse of `stream-json` → normalised events.
- Model: `--model <id>` or settings `model`.

## Codex (`codex`)

- Headless: `codex exec "<prompt>" --json --skip-git-repo-check -m <model>
-C <cwd>` → JSONL events (`codex exec --help` confirms `--json` = "Print
  events to stdout as JSONL").
- Resume: `codex exec resume <id>` or `--last`.
- Auth: `atlas setup codex` writes `~/.codex/config.toml`
  `[model_providers.atlas]` + `auth.json`; `CODEX_NON_INTERACTIVE=1` for
  non-TTY.
- **Integration:** spawn `codex exec` with `--json`; parse JSONL; capture
  session id for `resume`.

## Hermes (`hermes`)

- Headless one-shot: `hermes -z "<prompt>"` → prints only the final response
  (`-z/--oneshot`). Less granular than JSONL, but works.
- Better: **`hermes serve`** — "Start the Hermes backend server (headless;
  powers the [dashboard/API])". If it exposes an HTTP/WS API this is the
  richest integration; needs verification (open-questions §1). Fallback = `-z`
  per message.
- Resume: `--resume SESSION`, `--continue [name]`, `hermes sessions`.
- Auth: `atlas setup hermes` sets `model.provider: custom` +
  `base_url: http://127.0.0.1:8788/v1` + `api_key: atlas` in
  `~/.hermes/config.yaml`.
- **Integration (v1):** spawn `hermes -z "<prompt>"` per turn, stream stdout
  as plain text events. Upgrade to `serve` API in a later phase if confirmed.

## Normalised event contract (backend → frontend)

Every agent's raw output is translated into:

```json
{"type":"agent_output","session_id":"…","delta":"…","ts":…}
{"type":"agent_status","session_id":"…","status":"active|awaiting_input|done|failed"}
{"type":"agent_tool","session_id":"…","name":"Bash","detail":"…"}   // when available
```

Adapters implement `parse_line(line) -> [events]`:

| Agent  | Parser                                                          |
| ------ | --------------------------------------------------------------- |
| Claude | `json.loads(line)` → map `type` (`assistant`/`result`/`system`) |
| Codex  | `json.loads(line)` → map JSONL event kinds                      |
| Hermes | raw text → single `agent_output` delta; process exit → `done`   |

## Completeness/error detection (do NOT trust the UI alone)

- **Claude:** `stream-json` emits a terminal `result` event with
  `is_error` — reliable completion signal.
- **Codex:** process exit + final JSONL event; exit code drives status.
- **Hermes:** `-z` returns when the run ends; exit code drives status.
- Backstop: every session also watches the child process `returncode`; a
  non-zero exit with no completion event ⇒ `failed`.

## Detecting "needs input"

Headless modes don't prompt mid-run (they're non-interactive). "Awaiting
input" therefore means: **the previous turn finished and the session is idle,
ready for the next prompt.** We surface that as `awaiting_input`, not a
protocol-level prompt. Documented explicitly to avoid false promises.

## Version sensitivities

- Claude `--output-format stream-json` requires `--verbose` and `--print` (per
  help text). Pin minimum behaviour; older versions lack it → fall back to
  plain `-p` text streaming.
- Codex `--json` is current; older Codex may differ. Fall back to plain text.
- Hermes `-z` is stable; `serve` API unverified.
  All fallbacks degrade to **plain-text stdout streaming**, which always works.
