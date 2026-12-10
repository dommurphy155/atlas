# Changelog

## 0.6.0 — 2026-12-09

- **Password-only dashboard auth.** Removed TOTP second factor, recovery
  codes, and the TOTP envelope-encryption machinery (and the `pyotp` /
  `bcrypt` dependencies). Local single-admin deployment: Argon2id password,
  session + CSRF, step-up re-auth, exponential lockout, HMAC audit chain.
  Existing `totp_*` / `recovery_*` schema is dropped by migration.
- 400-repair double-penalty fix; browser-origin mutation guards
  (same-origin Origin + Sec-Fetch-Site + JSON content-type);
  Anthropic SSE ordering (message_delta after final block stop, with
  usage); free-tier semaphore scoping; release workflow on tags.

## 0.5.0

First hardened release line. Highlights:

- Fail-closed proxy bind (non-loopback requires `ATLAS_API_TOKEN`) and
  streamed inbound body cap.
- TOTP replay protection (matched-step claim); TOTP enrollment required
  under TLS.
- Terminal creation requires a fresh password (login window no longer
  suffices).
- npm tarball now ships the built dashboard frontend with a SHA-256
  manifest verified before extraction; `--rollback` supported.
- WebSocket-primary chat/live transport; discovery index for session lists.
- Single version source (`proxy/config.py` VERSION, mirrored by npm).

Earlier history is in git log (`git log --oneline`).
