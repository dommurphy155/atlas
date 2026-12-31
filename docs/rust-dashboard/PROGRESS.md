# Rust dashboard progress
Branch feat/rust-dashboard-daemon. Main/live Python untouched. No merge/cutover without Dominic explicit say-so.
Phase 0-1: crate, golden harness, core server/auth/static/security headers/CSRF/lockout/appearance.
Phase 2: 42 read routes (analytics/config/models/overview/system/live/logs/git/harness/keys/security/folders/commands/capabilities/search/native-models/usage).
Phase 3: session patch/edit/retry/approvals+rules/attachments/notifications/settings/push (VAPID+RFC8291)/folders recent; agent spawning/framing Claude stream-json, Codex app-server+exec fallback, Hermes ACP+fallback, OpenCode/Pi JSON; FIFO queue max20, process-group cancel, native discovery/adoption. Main message/cancel/delete/WS wired to phase3 dispatch/cancel/frames.
Phase 4: all 19 operator/voice routes, brain choose port, memory/audit/undo/consents, voice via persistent Python bridge to Moonshine/Piper sidecar. Operator tool-execution loop not ported (atlas dispatch 501).
Phase 5: room CRUD/messages/timeline/tasks/approvals/checkpoints/digest/changes/WS, terminals PTY, system/config/git/keys/harness/local-model/security writes. Room dispatcher not ported (dispatch unavailable note); harness/local/proxy ops delegate to Python service subprocess.
Phase 6: WASM measured, ship none (see PHASE6-WASM.md). Diff kernel only candidate, JS fix first.
Phase 7: golden contract PASS 88/88 vs Rust binary. Rollback drill PASS Rust->Python->Rust same temp data. Bench temp seeded, load ~4-5: health p50 Rust 1.7ms vs Python 8.8ms, auth/status 5.4 vs 19.5, index 1.8 vs 15.5; RSS Rust ~9MB vs Python ~77MB. Binary 8.6M. Cargo tests 5/5.
Remaining parity gaps: operator loop, room dispatcher, catalogue fetch refresh, sampler thread (lazy on read), warm harness processes, real harness/push/Playwright/iPad soak, quiet-box bench. Cutover gated on Dominic.
