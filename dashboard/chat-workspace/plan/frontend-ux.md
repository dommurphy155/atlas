> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Frontend / UX

Matches `reference-design.jpeg` while using the **existing Atlas design
system** (`tokens.css`, `app.css`, `ui.tsx`). No new theme.

## Layout (from the reference)

```
┌ Sidebar ┬─────────────────────── TopBar (search, bell, account) ─────────┐
│ (existing│  PageHead: "Chat — Chat with your AI agents…"                  │
│  NAV +   │  AgentPicker row:  [Claude Code ●] [Codex ●] [Hermes ●] [+Add]  │
│  Chat)   │  TabBar:  [Claude-1 ×][Codex-2 ×][Hermes-3 ×][+ New Tab]        │
│          ├───────────────┬───────────────────────────────────────────────┤
│          │ Sessions      │  Conversation                                 │
│          │ + New Session │  header: agent ● Active · model · Open in Tab │
│          │ · active card │  messages (user / agent bubbles)              │
│          │ · done/failed │  Thinking… indicator                          │
│          │ + View all    │  Composer + quick actions                     │
└──────────┴───────────────┴───────────────────────────────────────────────┘
                          NotificationCentre (popover from bell)
```

## Navigation

- Add one entry to `Sidebar.NAV`: `{ id:"chat", label:"Chat", icon:MessageSquare,
section:"Account", beta:true }`.
- `App.tsx`: `{page === "chat" && <Chat go={go} />}`.
- BETA badge per the reference.

## Components (new, under `src/pages/chat/`)

- `Chat.tsx` — page shell, selects agent, owns tab state.
- `AgentPicker.tsx` — agent chips with installed/configured dot (from
  `/api/chat/agents`), "+ Add Agent".
- `TabBar.tsx` — open workspace tabs (agent + terminal), close, + New Tab.
- `SessionSidebar.tsx` — sessions list, + New Session, status dots, rename/delete.
- `Conversation.tsx` — message stream + composer.
- `Composer.tsx` — textarea + agent select + actions (open terminal, switch
  agent, view sessions, check status).
- `TerminalPane.tsx` — xterm.js bound to a terminal session.
- `NotificationCentre.tsx` — bell popover, list, mark-all-read, deep links.
- `StatusDot.tsx` — active/done/failed/awaiting/derror mapping to tokens.

## State

- `useChatSocket()` hook: opens `/api/chat/ws`, subscribes per open tab,
  dispatches events to a reducer keyed by sid/tid.
- Tab state in `Chat.tsx` (array of `{kind:'agent'|'terminal', id, agent}`).
- Switching tabs keeps backend alive; the frontend keeps a per-tab buffer and
  re-subscribes on focus.

## Design fidelity (tokens)

- Backgrounds `--bg`/`--surface`; borders `--border`/`--border-soft`.
- Accent `--accent` (#e8a33d) for active agent ring, primary buttons, the
  active tab underline, and the composer send button (as in the reference).
- Status: `--ok` green dots (done), `--warn` amber (awaiting), `--bad` red
  (failed), `--info` blue (working), `--accent` pulse (active).
- Hairline dividers, tight radii, mono font for terminal, Inter for chat.

## States

- **Loading**: skeleton (existing `.skeleton`).
- **Empty**: "No sessions yet — start one" / "Select an agent to begin".
- **Error**: inline banner with retry (e.g. agent not installed → link to
  Integrations page).
- **Disconnected**: banner "Reconnecting…" with auto-retry.

## Responsive

- ≥1100px: three-column (sidebar | sessions | conversation).
- 768–1100px: sessions collapse to a dropdown; conversation full width.
- <768px: single column, tabs scroll horizontally, sidebar via existing
  hamburger; composer sticky.

## Accessibility

- Tabs: `role="tablist"`/`tab`, arrow-key nav, `aria-selected`.
- Streaming output: `aria-live="polite"` region, throttled to avoid spam.
- Notification list: `role="status"` count; keyboard focus trap in popover.
- Terminal: focusable, keystrokes sent only when focused; a visible "click to
  focus" hint. Respect `prefers-reduced-motion` (disable pulse).
- All icons have `aria-label`; colour is never the only status signal (dot +
  text).

## Keyboard shortcuts

- `⌘/Ctrl+K` search (existing TopBar).
- `⌘/Ctrl+T` new tab, `⌘/Ctrl+W` close tab, `⌘/Ctrl+1..9` switch tab.
- `Esc` closes popovers.
  Documented in a "?" help sheet.

## Skills

The `/impeccable` and frontend/accessibility skills are consulted for component
structure, spacing scale, focus, and motion — applied within the existing
Atlas tokens rather than introducing a second design language.
