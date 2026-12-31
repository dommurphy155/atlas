# Rust in Atlas — selective sidecars, not a rewrite

Status: **checkpoint 1 (voice sidecar), branch `feat/rust-reimplementation`.**
Nothing here is in the live call path. The flag defaults off, Python
is the reference implementation and the automatic fallback, and
rollback at every phase is "flag off".

## Why selective

Measured 2026-12-30 on the Muse VM (4 vCPU), stdlib-only Rust
(`rustc -O`, no crates) vs Python 3.12, same workloads, outputs
verified identical (frame/token counts). Reproduce with
`rust/bench/bench.rs` + `rust/bench/bench.py`.

| Workload | Rust | Python | Ratio |
|---|---|---|---|
| Audio: 20×60s 48k stereo →16k mono + RMS/VAD frames | 55ms | 4,785ms naive / 1,278ms numpy | 86× / **23×** |
| Proxy: 200k SSE chunks parse+route+token count | 34ms | 862ms | **26×** |
| CLI: 50k JSONL session lines field extract | 10ms | 166ms | **17×** |
| Startup: 20 runs | 0.33s (incl. CLI work) | 0.56s (bare interpreter) | ~2×+ |
| Peak RSS (audio) | ~16MB | ~309MB (naive list workload) | ~19× |
| Binary | 373KB stripped | n/a | — |

Honest interpretation: Rust wins every CPU loop by 17–86×, but the
user-perceptible bottlenecks are not these loops — call latency is
Moonshine STT (~546ms) + brain TTFT + Piper, proxy latency is the
provider network, and per-frame/per-chunk Python cost is already
sub-millisecond. Rust buys CPU headroom, concurrency, lower RAM and
faster CLI startup. That justifies sidecars at the hot edges; it does
not justify a big-bang rewrite of a working dashboard/proxy.

## Phase 1 — voice sidecar (this checkpoint)

- `rust/crates/atlas-voice-sidecar/` — stdlib-only TCP sidecar.
  Protocol: `HEALTH` → `OK …`; `AUDIO <n>` + n i16-LE 48 kHz stereo
  samples → `AUDIO frames=F speech=S mean_rms=R` (16 kHz mono downmix,
  20 ms frames, VAD at RMS > 500). Input capped at 2 minutes of audio.
- `dashboard/api/services/atlas/rust_sidecar.py` — Python client.
  `ATLAS_RUST_VOICE_SIDECAR=1` enables it (default **off**);
  `ATLAS_RUST_VOICE_SIDECAR_ADDR=host:port` overrides
  `127.0.0.1:8799`. Every call is health-checked first; flag off,
  sidecar down, timeout or malformed reply all fall back to the
  identical Python implementation. Only the `via` field differs.
- `voice.py` does **not** import the client yet (a test guards this).
  Wiring it into conditioning/VAD is the next checkpoint, after the
  binary is built and dogfooded standalone.
- `scripts/build_rust_sidecars.sh` — installer hook: builds the
  workspace if cargo is present, otherwise prints that the Python
  path stays and exits 0. It never fails an install. Stdlib-only
  means the build works offline (`cargo build --offline`).
- `tests/test_rust_voice_sidecar.py` — compatibility: flag-off opens
  no socket, healthy sidecar matches Python exactly, dead/unhealthy/
  garbage sidecar falls back, no-cargo build keeps Python.

Integer parity detail: mono downmix is floor((l+r)/2). Python `//`
floors; Rust uses `div_euclid` so negative odd sums match bit-for-bit.

### Phase 1 exit criteria (before any live wiring)

1. `cargo test` green in `rust/` on a machine with cargo (the VPS and
   the Muse VM currently have no cargo/rustc — Python tests are the
   gate until then, and the prototype binary already proved the
   protocol end-to-end).
2. Real binary vs Python fuzz comparison over recorded/synthetic
   audio, including silence, clipping and negative-heavy samples.
3. Dogfood with flag on outside the call path; then wire into
   `voice.py` conditioning behind the same flag, default off.
4. Default-on only after a dogfood period with zero fallbacks that
   weren't deliberate; auto-fallback stays forever.

## Phase 2 — proxy SSE streaming sidecar (planned, not started)

Target: SSE chunk parse/route/token-count in the proxy hot loop
(26× measured). Shape: same pattern — sidecar or, if IPC cost eats
the win at real chunk sizes, a stdlib-only helper process the proxy
streams through. Python `proxy/streaming.py` stays reference +
fallback; shadow mode first (Rust parses in parallel, outputs
compared, Python result served) before Rust ever serves a byte.
Gate: byte-identical forwarded streams on recorded provider traffic,
including malformed/partial chunks and empty-content retries.

## Phase 3 — CLI helpers (planned, not started)

Target: session JSONL scanning / field extraction for CLI startup
and listing (17× measured, plus ~2× startup). Shape: small
`atlas-cli-helper` binary invoked by the Python CLI when present,
identical output, silent fallback to the Python scan when absent.
Gate: identical listings on real session dirs; no behaviour change
when the binary is missing.

## Non-goals

- No rewrite of dashboard, proxy routing, providers or onboarding.
- No crates until a phase proves stdlib is the bottleneck; every
  dependency is an install-time failure mode on user machines.
- No required Rust toolchain: an Atlas install without cargo is a
  complete, supported install, forever.
