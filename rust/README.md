# Rust in Atlas — selective sidecars, not a rewrite

Status: **checkpoint 4 (voice conditioning + proxy SSE shadow, live-wired + CLI helper), branch `feat/rust-reimplementation`.** All flags default off; live paths pure Python unless enabled. Python is reference + automatic fallback, and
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
  with a 50–90 Hz ramp (fast f32 FFT: real-input packing into a
  half-size mixed-radix/Bluestein transform rewriting only the
  sub-90 Hz bins, specialised radix-2/3/4/5 butterflies with
  runtime AVX2/FMA dispatch, cached plans and pooled scratch
  buffers; the original f64 FFT remains as reference and as the
  path for extreme amplitudes),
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
  measured worst case ~4e-7; silence is exact).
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

Latency: the conditioning FFT was optimised after the first
checkpoint measured ~14 ms (1 s, IPC included) vs ~1.4 ms for
NumPy. Profiling showed page faults on fresh scratch allocations
dominating the transform itself, hence the buffer pool and plan
cache. In-process compute medians on the VPS (release build,
loaded machine; reproduce with the ignored bench_condition cargo test and rust/bench/bench_condition.py):

| Input | Rust compute | NumPy reference |
|---|---|---|
| 1 s (24000) | ~0.43 ms | ~1.5 ms |
| 1 s + 1 sample (24001, Bluestein) | ~7.5 ms | ~15 ms |
| 3 s (56000) | ~1.1 ms | ~2.2 ms |
| 5 s (88000) | ~1.7 ms | ~3.6 ms |
| 60 s (968000) | ~52 ms | ~120 ms |
| varying 1–2 s lengths (plan-cache misses) | ~7.1 ms median | ~10–12 ms median |

End-to-end over the TCP protocol adds IPC/thread-spawn latency
(~1 ms floor on this VPS under load), so small inputs are
IPC-bound either way; the compute gap that blocked default-on
is closed. Flag off remains the live default until dogfooding.

### Phase 1 exit criteria

1. ~~`cargo test` green in `rust/`~~ — done (11 tests + 1 ignored bench: summary,
   clipping/negative extremes, f64/f32 FFT vs naive DFT,
   conditioning parity vs the f64 reference at 2e-6).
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

## Phase 2 — proxy SSE shadow analyzer (live shadow wired)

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
- `proxy/streaming.py` now taps the raw upstream chunks into
  `LiveShadowTap` as they are read (including the probe-replayed
  prefix, exactly once). Flag off the tap retains nothing and
  schedules nothing — zero behaviour change. Flag on it buffers a
  bounded copy (16 MiB cap; overflow frees the buffer and skips the
  stream) and, when the stream ends for any reason (complete,
  provider error, timeout, client cancel/disconnect), runs the
  comparison in a worker thread from a background task, at most 2
  pending at once (extras skipped, never queued). Served bytes are
  always the Python loop's own; the result is only logged, as
  metadata (parity ok/unavailable/mismatch/skipped, outcome, byte/
  chunk/frame counts, first differing frame index and field names —
  never frame content, provider/model strings or exception
  messages). Streams the empty-stream probe discards before the
  loop (empty 200 / prompt fault) are not tapped. Recorded-traffic
  parity from dogfooding with the flag on is the next gate; Rust
  serving a byte needs its own flag and gate after that.
- `tests/test_rust_proxy_live_shadow.py` — live-loop wiring:
  flag-off served bytes identical with no subprocess/task, flag-on
  parity/mismatch/missing/slow binary all serve identical Python
  bytes, mismatch logs carry no stream content, overflow/busy
  bounds skip, cancel/disconnect still schedules exactly once and
  releases the pool/semaphore.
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

## Phase 3 — CLI/TUI helpers (this checkpoint)

Inventory of the CLI/TUI hot helpers, and what was done with each:

| Helper | Where | Verdict |
|---|---|---|
| Session JSONL meta scan (title/cwd/id/last-activity, head+tail seek) | `dashboard/api/services/chat/discovery_pkg/{common,claude,codex,pi}.py`, used by dashboard + TUI local backend listings | **Done** — Rust batch helper below |
| Codex `session_index.jsonl` title index | `discovery_pkg/codex.py::_codex_index` | **Done** — same helper |
| Token-usage log scan (`atlas tokens`) | `atlas/bin/tokens_cli.py::collect_usage` (regex over rotated proxy logs) | Not yet: regex/sanitize parity is its own checkpoint; run is user-invoked, not per-listing |
| TUI room rendering (`clean_body`, `md_lite`, `tool_line`, dedupe) | `tui/room_render.py` | Not worth it: small strings, IPC would eat the win |
| Hermes/OpenCode discovery | `discovery_pkg/{hermes,opencode}.py` (JSON dumps / SQLite) | Not JSONL; separate shape if ever |
| Log tail summary | `dashboard/api/services/log_service.py` (TUI overview/logs) | Belongs with phase 2 proxy/log work |

What shipped:

- `rust/crates/atlas-cli-helper/` — stdlib-only batch scanner.
  `meta <claude|codex|pi>` reads `{"path","slug"}` JSON lines on stdin
  and writes `{"path","meta"}` lines (meta = the exact dict the Python
  provider returns, or `null` for an unreadable/dropped file);
  `codex-index` returns the `{session_id: title}` map; `health`
  identifies it. Batches of 32+ files fan out over up to 4 threads,
  output order preserved. Read-only, same head/tail byte budgets,
  same title/truncation/timestamp rules as Python.
- Parity strategy: anything the helper cannot reproduce bit-for-bit
  (invalid UTF-8 where Python inserts U+FFFD, lone surrogates in JSON
  strings, exotic timestamps `fromisoformat` might accept, non-scalar
  Pi ids, over-deep nesting) yields `{"__fallback__":true}` instead of
  a guess, and the client redoes the whole batch in Python. Identical
  output is therefore guaranteed by construction, not just by tests.
- `dashboard/api/services/chat/discovery_pkg/rust_cli.py` — client.
  `ATLAS_RUST_CLI_HELPER=1` enables it (default **off**: no spawn, no
  stat); `ATLAS_RUST_CLI_HELPER_BIN` overrides
  `rust/bin/atlas-cli-helper`. Missing/garbage/timing-out helper,
  wrong row count, path echo mismatch, wrong meta shape — all fall
  back to the Python scan. Wired into `_discover_claude`,
  `_discover_codex`, `_discover_pi` and `_codex_index`; the per-file
  Python meta functions remain the reference and the fallback.
- `scripts/build_rust_sidecars.sh` now builds/copies both binaries;
  still never fails an install without cargo.
- `tests/test_rust_cli_helper.py` — flag-off spawns nothing,
  missing/garbage/wrong-shape/fallback-marker helpers all return
  identical listings via Python, and (when cargo or a prebuilt binary
  is present) the real helper matches Python per-file and per-listing,
  including a >2 MiB transcript (tail seek), empty/malformed/sidechain
  records, unicode titles, unreadable/missing files, and exotic input
  that must decline to Python.

Measured on the VPS against the real session dirs (warm cache,
back-to-back, listings verified identical): Claude 135 sessions
~1.0–1.3 s Python → ~0.6 s Rust; Codex 189 sessions ~1.1–3.2 s →
~0.7–1.3 s; Pi 29 sessions a wash (spawn overhead). That is ~1.5–2.5×,
not the synthetic 17× field-extract number: real listing is bounded by
reading 2 MiB heads and scanning huge content strings, which Python's
C `json` already does fast. The Rust win here is CPU headroom and
thread fan-out, not an order of magnitude — which is why the flag
stays off until dogfooded.

### Phase 3 exit criteria (before default-on)

1. Dogfood with `ATLAS_RUST_CLI_HELPER=1` on a real install; zero
   fallbacks that weren't deliberate exotic input.
2. `atlas tokens` log scan as a second helper subcommand if the
   dogfood shows the pattern is worth extending.
3. Default-on only after that; auto-fallback stays forever.

## Non-goals

- No rewrite of dashboard, proxy routing, providers or onboarding.
- No crates until a phase proves stdlib is the bottleneck; every
  dependency is an install-time failure mode on user machines.
- No required Rust toolchain: an Atlas install without cargo is a
  complete, supported install, forever.
