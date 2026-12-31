# Lane D: real turns + push (2026-12-31)

Isolation: worktree /root/atlas-rust-lane-turns (lane/rust-turns from
39c2200), Rust daemon on 127.0.0.1:18081, seeded temp data
/tmp/lane-turns-seed (contract harness seed), session cwd inside the
seed, VAULT_HOOK_RUNNING=1 so vault hooks no-op. Live Python dashboard
(8080) and main untouched. Real harness configs under /root were read
by the agents as in production; native session files were created by
the harnesses. Codex additionally needed a temp CODEX_HOME (below).

## Real turns (exact-token prompt, then a resume turn, same ref)

- Claude Code: done 46s, resume done 34s, ref unchanged.
- Codex (app-server): done 19s, resume done 6s, ref unchanged.
  With the live /root/.codex/config.toml it fails before the prompt:
  the stale [model_providers.atlas] table has wire_api="chat" and
  base_url 127.0.0.1:8789 (dead); codex-cli 0.177.4 rejects the whole
  config ("wire_api = chat is no longer supported"). Python would fail
  identically. Temp CODEX_HOME with atlas provider
  wire_api="responses", base_url 127.0.0.1:8788/v1 passes. Live config
  was not edited; fixing/repairing that table is a live-config job.
- Hermes (ACP): done 126s, resume done 59s, ref unchanged. Under load
  (load avg >20 from parallel lanes) the first attempt hit the 90s ACP
  handshake timeout (same as Python), fell back to one-shot, then
  "produced no output for 180s". Direct ACP probe: initialize ~18s,
  session/new ~11s more, mostly plugin discovery.
- OpenCode: initially failed "Unrecognized flag: --dir". Two installs
  exist: ~/.opencode/bin v2.5.1 (no run --dir) wins the extra-paths
  order over ~/.npm-global/bin 1.18.16 (has --dir); Python passes
  --dir too, so live Python is broken the same way. Fixed in this lane
  by probing run --help once per binary+mtime. After fix: done 24s,
  resume done 6s, ref unchanged.
- Pi: done 21s, resume done 9s, ref unchanged.

## Queue / approvals / cancel (Codex ask mode)

Claude could not raise a card: live settings allow Bash(*).
- Approval: shell command raised approval_request
  (tool=Shell command, detail=/bin/bash -lc ...), allow -> file
  written, turn done.
- Queue: follow-up sent while approval-blocked returned
  queued=true position=1, ran after, FIFO order in messages,
  queued count back to 0.
- Deny: approval denied -> file absent, turn done.
- Cancel: cancel while approval pending -> status failed in 3s,
  file absent, approve-after-cancel 404, follow-up turn done
  (session reusable). Note: streamed assistant text from before the
  cancel is persisted even though status=failed.

## Push (no real device)

Temp DB only, fake subscriptions with real P-256 UA keys:
- Invalid host subscribe -> 400 unknown push service.
- FCM fake endpoint push/test -> pruned=1 (410). Control: same
  request with a corrupted VAPID signature returns 403 from FCM, so
  410 proves Rust VAPID signing + RFC8291 encryption are accepted.
- Mozilla fake endpoint -> pruned=1 (404).
- Apple fake endpoint -> failed=1 (400 BadDeviceToken; Apple checks
  the token before VAPID, Python parity).
- Unsubscribe -> subscriptions 0. Real-device delivery not tested.

## Fixes in this lane (phase3.rs)

1. OpenCode --dir probe (above).
2. drain_queue atomic busy claim (CAS before pop): check-then-pop
   could race try_begin and admit a fresh send plus a queued turn
   concurrently.
3. Turn deadline / no-output / incomplete errors now reap the child
   (TERM group, 2s, KILL) and clear pid/stdin instead of leaking a
   running agent process into the next turn.

cargo test --release -p atlas-dashboard: 5/5 pass.

## Gaps

- Codex live config repair (wire_api/base_url) not done: live change.
- Claude/Hermes approval cards not exercised (Claude Bash(*) allow;
  Hermes approval untested). Codex approval allow/deny/cancel done.
- Push to a real subscribed device not tested (by design).
- Hermes ACP handshake is load-sensitive at the shared 90s deadline.
