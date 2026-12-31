# Atlas TUI

Terminal-only Atlas dashboard. `atlas tui` runs the Rust TUI
(`rust/crates/atlas-tui`, phase 6 in `rust/README.md`) when its binary
is built, and falls back to this Python/Textual TUI when it is
missing, opted out (`ATLAS_RUST_TUI=0` / `ATLAS_TUI_PYTHON=1`), or
cannot take the terminal (exit 42). Both share the same backends:
the Rust binary talks to `tui/bridge.py`, which reuses `LocalBackend`
/ `AtlasClient` exactly.

    .venv/bin/pip install -r requirements.txt
    atlas tui

**Independent of the web dashboard.** Locally the TUI never talks to
the dashboard service: no dashboard configured, no account, no
password, nothing on port 8080 required. It reads Atlas state
directly — proxy health/keys on 127.0.0.1:8788, `runtime_provider.json`
and `.env` config, the proxy log file — and imports the chat/room
service layer as a library for Multi-Chat, against the same
SQLite state the web UI uses when it exists. Local shell
access is the credential. Overview, Monitoring, Providers, Logs,
Chat and Multi-Chat all work with the dashboard stopped or never
installed.

Remote mode is opt-in: set `ATLAS_TUI_URL` to a dashboard URL and the
TUI speaks its HTTP API instead (loopback local-trust session, or
`ATLAS_TUI_USERNAME` / `ATLAS_TUI_PASSWORD` / login form for remote).

Navigation: **arrow keys + Enter only** — Up/Down move, Enter
opens/selects/sends, Left/Right switch panels and harness,
Esc/Backspace back to the sidebar, focus always highlighted.
Extras (never required): `1`-`7`, `r` refresh, `a`/`d` approve/deny,
`x` stop-all, `q` quit.

Panes: Overview, Chat, Multi-Chat room + task
board, Providers & Routing, System Settings (read-only), Monitoring
(live requests + logs), Security & Account (read-only audit).

**Chat is a launcher, not home-built chat.** Pick Claude/Codex/
Hermes, then New or Resume: Atlas suspends and execs the native
TUI (`claude` / `claude --resume` picker, `codex` / `codex resume`
picker, `hermes --tui` / `hermes sessions browse` picker). Session
scroll/preview, thinking, tools, diffs — all native. Exit the
harness to return to Atlas. Only Multi-Chat is home-built, as it
has no native equivalent.

## Room blend map (Multi-Chat overhaul)

The room is the one home-built chat, so it deliberately blends the
best of the three native TUIs instead of inventing a fourth dialect:

| Feature | Source |
|---|---|
| Identity-coloured message blocks, left rule, role + time header | Claude Code |
| Spinner verbs + elapsed + tokens while working | Claude Code |
| Tool-call blocks `⏺ Tool(args)` / `⎿ result`, `o` expands | Claude Code |
| Green/red diff rendering in results | Claude + Codex patch view |
| Todo/plan checklist ☑/☐ | Claude Code |
| Esc interrupt, queued messages while busy | Claude Code |
| @mention + slash-command autocomplete (`/stop /status /board /approve /deny /clear /help`) | Claude Code |
| Status line: room, cwd, presence, steps budget, tokens | Claude + Codex session header |
| Approval card: Allow once / Don't ask again / Deny, keyboard + tap | Codex approval modes + Claude prompts |
| Verdict framing (✓ PASS / ✗ FAIL), dim status summaries | Codex review/reasoning summaries |
| Task board state glyphs ☐ ◐ ◑ ⚠ ☑ ✗, assignee identity | Codex plan + Atlas board |
| Personality roles ◆ Hermes orchestrator / ✳ Claude coder / ⬡ Codex reviewer, presence + activity verbs | Hermes |

Backend/dispatcher unchanged; rendering lives in `tui/room_render.py`
(pure functions, unit-tested). Room polls every 2s, spinner ticks
locally, cursor/scroll preserved across refreshes.
