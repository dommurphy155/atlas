# Rust dashboard progress
Phase 0: crate, pinned deps in Cargo.lock, baseline bench. Golden harness pending.
Phase 1: core server, static PWA precompressed/ETag/SPA, security/host/origin/CSRF middleware, SQLite schema, auth status/login/logout/me/setup, Argon2, lockout, session IP pin, appearance.
Phase 2 partial: sessions list, settings, notifications, folders, approval rules, agents read APIs.
Phase 3 skeleton: session create/detail/message queue persist/cancel/delete, WS ping/subscribe. Agent spawning/framing/approvals/push not ported.
Phases 4-7 not started. No merge/cutover. Main/live Python untouched.
Smoke: seeded alternate port health/auth/login/me/appearance/SPA pass, RSS 6352 KiB, binary 3.6M.
