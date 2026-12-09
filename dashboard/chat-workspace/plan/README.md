> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Atlas Dashboard — Multi-Agent Chat Workspace

**Status:** Research complete → implementation authorised.
**Reference:** `reference-design.jpeg` (this directory) — visual/UX north star.

## Objective

A unified Chat workspace in the Atlas dashboard that lets users drive
**Claude Code**, **Codex** and **Hermes** — plus raw shell terminals — from one
polished interface, with multiple concurrent sessions/tabs, real PTYs, and an
actionable notification centre. Extensible to future harnesses without a
redesign.

## Scope of this plan

- Backend: new `/api/chat/*` routers, an agent session manager, a PTY terminal
  manager, a WebSocket event hub, a notification store.
- Frontend: a new `Chat` nav entry and workspace (agent picker, session
  sidebar, workspace tabs, terminal tabs, conversation view, notifications).
- Non-goals (v1): multi-user collaboration, remote/cloud sessions, mobile-native
  apps. Responsive web is required; native apps are not.

## Document index

| Doc                         | Purpose                                        |
| --------------------------- | ---------------------------------------------- |
| `README.md`                 | This file — overview, scope, index             |
| `codebase-audit.md`         | What exists today, reusable pieces, real paths |
| `requirements.md`           | Functional + non-functional requirements       |
| `architecture.md`           | System architecture, components, data flow     |
| `agent-integrations.md`     | Claude/Codex/Hermes invocation research        |
| `cross-platform.md`         | Windows/macOS/Linux strategy                   |
| `session-management.md`     | Session lifecycle, persistence, resume         |
| `terminal-management.md`    | PTY architecture                               |
| `realtime-events.md`        | WebSocket hub, streaming, notifications        |
| `frontend-ux.md`            | Layout, interaction, design system fit         |
| `security.md`               | Threat model + mitigations                     |
| `configuration.md`          | Settings, limits, user control                 |
| `testing-strategy.md`       | Unit/integration/e2e/cross-platform            |
| `implementation-roadmap.md` | Phased plan + acceptance criteria              |
| `open-questions.md`         | Uncertainties, assumptions to verify           |

## Guiding constraints

1. **Reuse, don't duplicate.** The harness adapter layer
   (`atlas/bin/harness/`), auth/CSRF/session (`dashboard/api/deps.py`),
   design tokens, and API client already exist and must be built upon.
2. **Real processes, real PTYs.** No simulated terminals.
3. **Cross-platform by design.** A `Platform` abstraction, not scattered
   `os.name` checks.
4. **Security is architectural.** A web terminal is a remote-code-execution
   surface; it must be gated as heavily as the proxy admin API.
5. **Never break existing Atlas.** Additive changes only; the proxy and all
   current dashboard pages keep working.
