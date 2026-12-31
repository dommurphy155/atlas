# Lane C: native ops

Branch `lane/rust-native`, base `39c2200`. Main/live untouched; this
lane only changes the Rust dashboard crate plus this note.

## Now native (no Python service subprocess)

- **Sampler thread**: `phase2::start_sampler` hooked in `main`,
  immediate tick then every 30s, same row values and 30s de-dupe as
  Python `analytics_service.Sampler`. Lazy on-read top-up retained.
- **Catalogue fetch refresh**: per-provider parsers ported from
  `atlas/bin/models.py` (OpenRouter existing, Kilo free inference,
  Dahl context/task union, NVIDIA slug inference, paid non-chat
  filtering + paid flag + default fallback, Inferaft verified lane,
  local phantom `default` filtering). Brain `gather()` refreshes a
  stale/missing cache natively with 10-minute failure backoff, and
  probes a configured local base URL when no model name is set.
- **Proxy runtime**: `crate::native` runtime engine (runtime_pkg
  parity): persisted choice, systemd-user, opt-in-only system systemd
  (`ATLAS_ALLOW_SYSTEM_SYSTEMD=1` + installed unit, never
  auto-selected), tmux, nohup with anchored pid-identity checks,
  manual. Status and start/stop/restart share mode selection.
- **Harness verify**: adapter probe + static parity for
  claude/codex/hermes/opencode/pi; deep status uses it; install-state
  route returns the real phase5 apply slot.
- **Local models**: load/unload (router HTTP), runtime
  start/stop/restart (candidate fallback + health check + persisted
  choice), select (start/load, managed slot, active source,
  runtime_provider merge-write, hot-switch poll, restart fallback),
  delete (shared-file + models-dir guards, external kept, managed
  slot clearing), probe (4-check tool-call suite, verification only
  upgraded on full pass), catalogue-update (HTTPS/loopback gate,
  mandatory sha256 sidecar, full schema validation, fail-closed,
  ETag/304, kept-shipped-newer), get_job registry fallback.
- **Voice**: Piper and Edge CLI legs and OpenAI TTS/STT HTTP legs run
  without the Python bridge (keys via curl stdin config, never argv).
  Filler generation and warm write the same disk cache. Explicit
  OpenAI STT pin is native; auto chain order unchanged
  (TTS edge -> piper; STT moonshine -> whisper via bridge).
- **Warm harness processes**: Claude stream-json, Codex app-server
  (thread + RPC seq preserved, acceptForSession survives) and Hermes
  ACP (session context preserved) are parked after a clean done,
  fingerprint + ref matched, stale output drained, idle-reaped after
  `ATLAS_HARNESS_IDLE_SECONDS` (default 2700). Cancel/delete evict.
  Failed/cancelled turns are never parked.

## Remaining gaps (honest)

- Harness **apply/install**: five adapters' installers, config
  orchestration and rollback still run the Python CLI layer.
- Local **install_runtime / install_model / benchmark** jobs: still
  Python children (downloads, hardware detection, estimator).
- Voice **Moonshine/Whisper/Kokoro/NVIDIA** legs and operator
  config/provider **undo**: still the Python bridge (ONNX /
  CTranslate2 / NVCF / tool executor). Piper/Edge CLIs are Python
  entry points on disk; the dashboard bridge is gone, the interpreters
  behind those two CLIs are not.
- Terminal PTY helper and `atlas update`: still Python.
- Runtime backends **launchd (macOS)** and **Windows scheduled-task**
  not ported; those hosts fall through to tmux/nohup/manual.
- OpenCode/Pi warm processes: one-shot transports, nothing to keep.
- Operator loop and room dispatcher: other lanes.
- No live soak (real harness turn, iPad, push) in this lane; tests are
  unit-level plus compile. Warm reuse in particular wants a real
  two-turn check per harness before cutover.

## Tests

`cargo test --offline -p atlas-dashboard` (see commit message / lane
report for the run). New unit tests: shlex quoting, pid identity,
catalogue URL gate + fail-closed validation, manual runtime messages,
warm expiry/fingerprint.
