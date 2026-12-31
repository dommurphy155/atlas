# Rust in Atlas — selective sidecars, not a rewrite

Status: **checkpoint 2 (voice conditioning wired + proxy SSE shadow), branch `feat/rust-reimplementation`.** Flags default off: live paths are pure Python unless explicitly enabled. Python remains the reference implementation and automatic fallback, and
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

## Phase 1 — voice sidecar (checkpoint 2: conditioning wired)

- `rust/crates/atlas-voice-sidecar/` — stdlib-only TCP sidecar.
  Protocol: `HEALTH` → `OK …`; `AUDIO <n>` + n i16-LE 48 kHz stereo
  samples → `AUDIO frames=F speech=S mean_rms=R` (16 kHz mono downmix,
  20 ms frames, VAD at RMS > 500; input capped at 2 minutes);
  `CONDITION <n>` + n f32-LE 16 kHz mono samples → `CONDITION <m>` +
  m f32-LE samples, m = n + 8000. Conditioning is the `voice.py`
  algorithm exactly: DC removal, 250 ms silence pads, FFT highpass
  with a 50–90 Hz ramp (f64 mixed-radix FFT for smooth lengths,
  Bluestein for arbitrary lengths, radix-2 for powers of two),
  clipping attenuation, and capped-gain
  quiet peak normalisation. Conditioning input is capped at 60 s;
  longer, empty or non-finite input stays on Python. Conditioning
  jobs are serialised in the sidecar so concurrent partial/final
  passes cannot multiply FFT memory/CPU.
- `dashboard/api/services/atlas/rust_sidecar.py` — Python client.
  `ATLAS_RUST_VOICE_SIDECAR=1` enables it (default **off**);
  `ATLAS_RUST_VOICE_SIDECAR_ADDR=host:port` overrides
  `127.0.0.1:8799`. Every Rust call is health-checked first; flag
  off, sidecar down, timeout, malformed/wrong-length/non-finite
  reply all fall back to the Python reference. The summary's core
  fields match exactly (only `via` differs); conditioned samples
  match to float32 FFT rounding error (fuzz-asserted at 2e-6,
  measured worst case ~7e-7; silence is exact).
- `voice.py` `_condition_audio` delegates to the client with
  `_condition_audio_python` as the fallback, so the API, output
  shape/dtype and non-array/empty pass-through are identical either
  way. Flag off opens no socket (a test guards this).
- `scripts/build_rust_sidecars.sh` — installer hook: builds the
  workspace if cargo is present, otherwise prints that the Python
  path stays and exits 0. It never fails an install. Stdlib-only
  means the build works offline (`cargo build --offline`).
- `tests/test_rust_voice_sidecar.py` — compatibility: flag-off opens
  no socket, healthy sidecar matches Python, dead/unhealthy/garbage/
  wrong-length/non-finite sidecar falls back, no-cargo build keeps
  Python, plus a real-binary parity fuzz (built when cargo is
  available, skipped otherwise) over silence, clipping rails,
  negative-heavy and seeded random audio for both the AUDIO
  summary/VAD fields (exact) and CONDITION output (2e-6). The fuzz
  rigs the Python fallback to explode, so a silent fallback cannot
  masquerade as Rust parity.

Integer parity detail: mono downmix is floor((l+r)/2). Python `//`
floors; Rust uses `div_euclid` so negative odd sums match bit-for-bit.

Latency honesty: conditioning is NumPy pocketfft's home turf, and
the stdlib-only scalar f64 FFT here does not beat it. Measured on
the VPS (release build, health check + IPC included): 1 s of audio
conditions in ~14 ms via Rust vs ~1.4 ms via Python; 5 s in ~67 ms
vs ~4 ms. The AUDIO summary/VAD integer path is where Rust wins
CPU; conditioning parity is proven and wired, but that latency gap
is a default-on blocker until the FFT is optimised (real-input
packing / f32 / radix-4) or dogfooding shows it does not matter
next to STT latency. Flag off remains the live default either way.

### Phase 1 exit criteria

1. ~~`cargo test` green in `rust/`~~ — done (8 tests: summary,
   clipping/negative extremes, FFT vs naive DFT, conditioning).
2. ~~Real binary vs Python fuzz over silence, clipping and
   negative-heavy samples~~ — done, seeded random included, in
   `tests/test_rust_voice_sidecar.py`.
3. ~~Wire into `voice.py` conditioning behind the same flag,
   default off~~ — done in this checkpoint.
4. Dogfood with the flag on (non-live first, then live) and watch
   for fallbacks and conditioning latency (see above); default-on
   only after a dogfood period with zero fallbacks that weren't
   deliberate and latency that is proven acceptable or optimised
   away. Auto-fallback stays forever, and rollback is still just
   flag off.

## Phase 2 — proxy SSE shadow analyzer (this checkpoint)

Target: SSE chunk parse/route/token-count in the proxy hot loop
(26x measured). This checkpoint is shadow-only by design:

- `rust/crates/atlas-proxy-sse/` — stdlib-only analyzer (own strict
  JSON parser, no crates). It ports `split_sse_frames`,
  `_classify_sse_frame`, `_is_content_sse_frame`,
  `is_openai_done_frame`, `extract_usage` and `_estimate_tokens`
  exactly, including their quirks (LF searched before CRLF, empty
  frame counts as done, structural-only error classification).
  Protocol: `HEALTH`, or `ANALYZE <n_chunks>` + length-prefixed raw
  chunks -> per-frame route/error/content/done/malformed/token/usage
  records with base64 frame bytes, a summary, and base64 of the full
  input so byte identity can be proven. Input capped at 16 MiB.
- `proxy/rust_sse_shadow.py` — Python client/reference.
  `ATLAS_RUST_PROXY_SSE_SHADOW=1` enables comparison (default
  **off**, no subprocess spawned); `ATLAS_RUST_PROXY_SSE_BIN`
  overrides binary discovery (`rust/bin/`, then `rust/target/`).
  The output bytes are ALWAYS the Python bytes — Rust bytes are
  returned only for parity comparison and are never served, even
  with the flag on and parity proven. Missing/dead/slow/garbage/
  mismatched Rust all fall back to the Python result.
- `proxy/streaming.py` does **not** import the client yet (a test
  guards this). Wiring shadow comparison into the live loop, then
  recorded-provider-traffic parity, are the next checkpoints; Rust
  serving a byte needs its own flag and gate after that.
- `tests/test_rust_proxy_sse_shadow.py` — byte-identical parity over
  OpenAI/Anthropic text+tool chunks, empty finish, errors (rate
  limit, content policy), content mentioning error words, CRLF,
  malformed/non-object frames, named-error non-JSON, partial tails,
  empty streams, unicode/escapes, multi-`data:` frames and usage —
  each whole, byte-by-byte, and in 3-byte chunks — plus flag-off,
  missing/garbage/wrong-bytes/slow binary fallback.
- `scripts/build_rust_sidecars.sh` now builds/copies both sidecars;
  still never fails an install without cargo.

Known intentional divergences, all fail-safe (parity=False, Python
served): JSON deeper than 128 levels, Python-only JSON constants
(`NaN`/`Infinity`), usage integers beyond i64, and non-object
`delta`/`content_block` shapes (counted non-content instead of
raising like the live helper).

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
