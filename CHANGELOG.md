# Changelog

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
