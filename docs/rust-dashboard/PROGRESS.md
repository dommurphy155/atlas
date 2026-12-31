# Rust dashboard progress
Branch feat/rust-dashboard-daemon. Main/live Python untouched. No merge/cutover without Dominic explicit say-so.
Phase 0-1: crate, golden harness, core server/auth/static/security headers/CSRF/lockout/appearance.
Phase 2: 42 read routes (analytics/config/models/overview/system/live/logs/git/harness/keys/security/folders/commands/capabilities/search/native-models/usage).
Phase 3: session patch/edit/retry/approvals+rules/attachments/notifications/settings/push (VAPID+RFC8291)/folders recent; agent spawning/framing Claude stream-json, Codex app-server+exec fallback, Hermes ACP+fallback, OpenCode/Pi JSON; FIFO queue max20, process-group cancel, native discovery/adoption. Main message/cancel/delete/WS wired to phase3 dispatch/cancel/frames.
Phase 4: all 19 operator/voice routes, brain choose port, memory/audit/undo/consents, voice via persistent Python bridge to Moonshine/Piper sidecar. Operator tool-execution loop ported on lane/rust-operator (see below).
Phase 5: room CRUD/messages/timeline/tasks/approvals/checkpoints/digest/changes/WS, terminals PTY, system/config/git/keys/harness/local-model/security writes. Room dispatcher not ported (dispatch unavailable note); harness/local/proxy ops delegate to Python service subprocess.
Phase 6: WASM measured, ship none (see PHASE6-WASM.md). Diff kernel only candidate, JS fix first.
Phase 7: golden contract PASS 88/88 vs Rust binary. Rollback drill PASS Rust->Python->Rust same temp data. Bench temp seeded, load ~4-5: health p50 Rust 1.7ms vs Python 8.8ms, auth/status 5.4 vs 19.5, index 1.8 vs 15.5; RSS Rust ~9MB vs Python ~77MB. Binary 8.6M. Cargo tests 5/5.
Remaining parity gaps: room dispatcher, catalogue fetch refresh, sampler thread (lazy on read), warm harness processes, real harness/push/Playwright/iPad soak, quiet-box bench. Cutover gated on Dominic.
Lane A (lane/rust-operator): native operator loop in operator.rs. Brain routing
(chain/fallback/probe/paid-boundary card+consent), streaming proxy transport,
48 tools with tiers T0-T3 + T4 hard deny, approval cards (240s timeout,
remembered rules), audit-before-execute, undo snapshots, memory retrieve/inject,
vault search/read/inbox-write, delegation watcher (persistent, exactly-once
delivery, approval-needed, orphan/timeout, resume on startup), fake brain.
Atlas dispatch/edit-rewind no longer 501. Cargo tests 12/12 incl. native
memory/hard-deny/approved-delegation-watcher integration test; fake-brain
end-to-end smoke (login, atlas session, tool loop, audit/usage/route/state).
Golden 84/88 in fresh worktree: 4 analytics diffs are environmental (recorded
values came from untracked repo proxy log, absent here; phase2 untouched).
Gaps: catalogue refresh still Python/CLI lane; harness apply + proxy restart
delegate to existing Python service helpers (as Python operator did); room
agent wake is room-dispatcher lane; health overview shapes reduced;
harness_configured/folder-search approximations; delegation busy-check race
(dispatch queues instead of erroring in that window); cancel checked between
steps, not instant mid-stream.
Lane C (lane/rust-native, see LANE-C-NATIVE-OPS.md): sampler thread, catalogue fetch refresh + per-provider parsers, native proxy runtime, harness verify, local load/unload/select/delete/runtime/probe/catalogue-update/get_job, piper/edge/openai voice legs + filler warm, warm Claude/Codex/Hermes processes. Cargo tests 11/11; sampler smoke row on startup. Remaining gaps: operator loop, room dispatcher, harness apply/install, local install/benchmark jobs, Moonshine/Whisper/Kokoro/NVIDIA voice + undo bridge, terminal PTY, atlas update, launchd/Windows runtime, real harness/push/Playwright/iPad soak, quiet-box bench. Cutover gated on Dominic.
Integrated lanes A-E: operator native, room dispatcher wakes agents, native catalogue/sampler/warm/proxy/harness/local/voice legs, real Claude/Codex/Hermes/OpenCode/Pi turns + push fake-sub proof, Playwright iPad/phone soak 44/44 on 39c2200. Cargo release atlas-dashboard 23/23 after integration fix (operator room post async through dispatcher). Remaining: harness apply/install + local install/benchmark + Moonshine/Whisper/Kokoro/NVIDIA voice bridge, Hermes ACP room transport, Codex live config repair (live change, Dominic gated), real-device push/iPad, quiet-box bench (load still >1), warmed RSS explanation (50-66MB soak vs 8MB boot), longer soak. No merge/cutover without Dominic explicit.
