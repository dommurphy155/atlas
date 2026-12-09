> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Security — Threat Model & Mitigations

The Chat workspace turns the dashboard into a **remote code execution surface**
(agents run code; terminals are literal shells). It must be at least as gated as
the existing proxy admin API — not less.

## Assets

- The machine's shell, filesystem, credentials (Atlas keys, `.env`).
- The Atlas proxy and its upstream keys.
- Dashboard admin session.

## Threats & mitigations

| #   | Threat                                                   | Mitigation                                                                                                                                                                                               |
| --- | -------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| T1  | Unauthenticated access to terminal/agent                 | Every REST + WS endpoint requires a valid session cookie. WS upgrade re-validates the session and Origin.                                                                                                |
| T2  | CSRF: malicious site triggers a chat/terminal action     | REST mutations require `x-csrf-token` (existing double-submit). WS: Origin allowlist check on upgrade.                                                                                                   |
| T3  | Session hijack via XSS                                   | Existing hardened CSP (`script-src 'self'`, no inline scripts, `script-src-attr 'none'`). Chat UI renders output as **text**, never `innerHTML`.                                                         |
| T4  | Terminal = arbitrary command execution                   | Accepted by design for an authenticated admin (equivalent to shell access). Opening, hijacking or closing a terminal always demands the password (`require_reauth_strict`). A step-up window (`require_reauth(..., allow_window=True)`) exists only for genuinely low-risk, reversible actions — currently just `POST /system/backup`. |
| T5  | Credential leakage via terminal output (e.g. `cat .env`) | Cannot prevent an admin from running commands — but never auto-inject secrets; PTY env excludes Atlas secrets where feasible; `log_service.redact()` applies to persisted transcripts.                   |
| T6  | Resource exhaustion (spawn storms)                       | Hard caps: `chat_max_active` sessions, `terminal_max` terminals; per-client WS queue bounds; PTY ring buffer caps; process reaping.                                                                      |
| T7  | One session interfering with another                     | Separate processes/PTYs; no shared mutable state except DB with `write_lock()`.                                                                                                                          |
| T8  | Orphaned processes after crash                           | Track child PIDs; reap on shutdown; dashboard restart marks stale sessions disconnected.                                                                                                                 |
| T9  | Path traversal in cwd                                    | `pathlib` normalise; (v1) allow any cwd the user can access, since a terminal is already shell access — documented, to be re-evaluated if Chat is exposed to non-admins.                                 |
| T10 | Env var exposure to child processes                      | Pass a minimal, explicit env (PATH, HOME, plus agent-specific like `CODEX_NON_INTERACTIVE`); do **not** forward the dashboard's full env including secrets.                                              |
| T11 | DoS via huge PTY output                                  | Backpressure + bounded buffers; slow-client `resync`.                                                                                                                                                    |
| T12 | WebSocket cross-origin hijack                            | Verify `Origin` on upgrade against `ALLOWED_HOSTS`/same-origin (fail closed), **and** authorise every `subscribe` / `terminal_input` by ownership: a terminal requires an unforgeable owner match and an unowned PTY is never created; a chat stream must be a row this process registered. Existence alone is never authorization. |
| T13 | Command injection into agent args                        | Never build shell strings; use `create_subprocess_exec` with argv lists. Prompt passed as a single argv element or via stdin — never `shell=True`.                                                       |
| T14 | Password written to a log via the URL                    | Re-auth secrets travel in the JSON **body**, never the query string, so they cannot land in an access log or `Referer`.                                                                                    |
| T15 | Forged client IP defeating lockout/audit                 | `X-Real-IP` / `X-Forwarded-For` are honoured only when the direct peer is a trusted proxy; otherwise the socket address is used.                                                                          |
| T16 | Unthrottled password oracle                              | `require_reauth` is rate limited and every attempt (success or failure) writes an audit row.                                                                                                             |
| T17 | Standing step-up grant surviving a credential change     | Changing the password or enrolling TOTP sets `reauth_at = 0` for every session, so the next sensitive action must prove the new credential.                                                              |

## Non-negotiables encoded in the implementation

1. `shell=True` is **never** used.
2. All chat REST routes: `require_session` + `require_csrf`.
3. Terminal create/close/delete and session delete: `require_reauth_strict`,
   always. The step-up window is opt-in per call site and used only by
   `POST /system/backup`. Password change and TOTP enrolment are strict and
   reset every session's step-up grant.
4. WS: session + Origin validated at upgrade, and every stream subscription
   authorised against the registry.
5. Output rendered as text in the UI (React escapes by default; we never use
   `dangerouslySetInnerHTML` for agent output).
6. Child env is allow-listed, not inherited wholesale.

## Assumptions stated plainly

- The dashboard is an **admin** tool for a single trusted operator on localhost
  (or behind nginx+tls). Chat does not add multi-tenant isolation; an admin who
  can open Chat already has shell-equivalent power. This matches Atlas's current
  trust model — but it is documented so no one mistakes Chat for a sandbox.
- If Atlas is ever offered multi-user, Chat must move behind per-user
  authorisation and OS-level sandboxing first.
