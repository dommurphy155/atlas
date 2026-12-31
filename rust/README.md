# Rust in Atlas — selective sidecars, not a rewrite

Status: **Rust on by default (voice FFT + proxy live shadow + CLI helper + tokens + log-tail/vault + full TUI).** There are no enable flags: every Rust path below is attempted first on live traffic, and Python is reference + automatic fallback only when a binary is missing/failing or declines exotic input. The installer/build script (`scripts/build_rust_sidecars.sh`) is self-healing — it finds cargo (including `~/.cargo/bin`, which non-login shells/systemd often lack on PATH), installs a minimal rustup user toolchain if there is none, builds offline, smoke-tests each binary and atomically installs it into `rust/bin/`. It never fails an install: no toolchain = identical Python fallback until the next install/update retries. Binary-location overrides (`ATLAS_RUST_*_BIN`, voice `ATLAS_RUST_VOICE_SIDECAR_ADDR`) remain for tests/operators; they are not on/off switches.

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
- `dashboard/api/services/atlas/rust_sidecar.py` — Python client,
  always attempted. `ATLAS_RUST_VOICE_SIDECAR_ADDR=host:port`
  overrides `127.0.0.1:8799`; `ATLAS_RUST_VOICE_SIDECAR_BIN` overrides
  the binary. Rust is attempted directly (no per-call health probe;
  replies are strictly validated), and on connection-refused on a
  loopback address the client auto-spawns the
  installed binary detached (rate-limited per address/binary, never
  over something else already listening) — nothing else starts this
  daemon, so without auto-spawn default-on would just fall back.
  Binary missing, spawn/health failure, timeout,
  malformed/wrong-length/non-finite reply all fall back to the
  Python reference. The summary's core
  fields match exactly (only `via` differs); conditioned samples
  match to float32 FFT rounding error (fuzz-asserted at 2e-6,
  measured worst case ~4e-7; silence is exact).
- `voice.py` `_condition_audio` delegates to the client with
  `_condition_audio_python` as the fallback, so the API, output
  shape/dtype and non-array/empty pass-through are identical either
  way. Missing binary = Python, identical output (tests guard this).
- `scripts/build_rust_sidecars.sh` — installer hook (see Status):
  self-healing cargo discovery/toolchain install, offline build,
  smoke test, atomic install into `rust/bin/`, never fails an
  install. Stdlib-only means the build works offline
  (`cargo build --offline`).
- `tests/test_rust_voice_sidecar.py` — compatibility: missing binary
  is pure Python, auto-spawn starts the real sidecar, healthy sidecar
  matches Python, dead/unhealthy/garbage/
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
is closed, and the sidecar is on by default (auto-spawned).

### Phase 1 exit criteria

1. ~~`cargo test` green in `rust/`~~ — done.
2. ~~Real binary vs Python fuzz~~ — done.
3. ~~Wire into `voice.py` conditioning~~ — done.
4. ~~Default-on~~ — done: no flag, client auto-spawns the sidecar,
   auto-fallback stays forever.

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
- `proxy/rust_sse_shadow.py` — Python client/reference. Comparison
  always runs (no flag); `ATLAS_RUST_PROXY_SSE_BIN` overrides binary
  discovery (`rust/bin/`, then `rust/target/`). The output bytes are
  ALWAYS the Python bytes — Rust bytes are returned only for parity
  comparison and are never served, even with parity proven (serving
  Rust bytes is a future cutover, not this phase). Missing/dead/
  slow/garbage/mismatched Rust = parity False, Python stands.
- `proxy/streaming.py` now taps the raw upstream chunks into
  `LiveShadowTap` as they are read (including the probe-replayed
  prefix, exactly once). The tap is always on: it buffers a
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
  loop (empty 200 / prompt fault) are not tapped. The always-on tap
  costs a bounded buffer copy per stream plus one background
  comparison (max 2 pending); recorded-traffic parity from live
  shadow logs is the gate for any future Rust-served byte.
- `tests/test_rust_proxy_live_shadow.py` — live-loop wiring: tap
  buffers/compares with no flag set, parity/mismatch/missing/slow
  binary all serve identical Python
  bytes, mismatch logs carry no stream content, overflow/busy
  bounds skip, cancel/disconnect still schedules exactly once and
  releases the pool/semaphore.
- `tests/test_rust_proxy_sse_shadow.py` — byte-identical parity over
  OpenAI/Anthropic text+tool chunks, empty finish, errors (rate
  limit, content policy), content mentioning error words, CRLF,
  malformed/non-object frames, named-error non-JSON, partial tails,
  empty streams, unicode/escapes, multi-`data:` frames and usage —
  each whole, byte-by-byte, and in 3-byte chunks — plus
  missing/garbage/wrong-bytes/slow binary fallback (parity False).
- `scripts/build_rust_sidecars.sh` builds/installs all sidecars
  (self-healing, see Status); never fails an install.

Known intentional divergences, all fail-safe (parity=False, Python
served): JSON deeper than 128 levels, Python-only JSON constants
(`NaN`/`Infinity`), usage integers beyond i64, and non-object
`delta`/`content_block` shapes (counted non-content instead of
raising like the live helper).

## Phase 3 — CLI/TUI helpers

Inventory of the CLI/TUI hot helpers, and what was done with each:

| Helper | Where | Verdict |
|---|---|---|
| Session JSONL meta scan (title/cwd/id/last-activity, head+tail seek) | `dashboard/api/services/chat/discovery_pkg/{common,claude,codex,pi}.py`, used by dashboard + TUI local backend listings | **Done** — Rust batch helper below |
| Codex `session_index.jsonl` title index | `discovery_pkg/codex.py::_codex_index` | **Done** — same helper |
| Token-usage log scan (`atlas tokens`) | `atlas/bin/tokens_cli.py::collect_usage` (regex over rotated proxy logs) | **Done** — phase 4 below |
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
- `dashboard/api/services/chat/discovery_pkg/rust_cli.py` — client,
  always attempted; `ATLAS_RUST_CLI_HELPER_BIN` overrides
  `rust/bin/atlas-cli-helper` (then `rust/target/release/`). Missing/garbage/timing-out helper,
  wrong row count, path echo mismatch, wrong meta shape — all fall
  back to the Python scan. Wired into `_discover_claude`,
  `_discover_codex`, `_discover_pi` and `_codex_index`; the per-file
  Python meta functions remain the reference and the fallback.
- `tests/test_rust_cli_helper.py` — default-on attempts the helper
  and falls back when it is missing,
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
thread fan-out, not an order of magnitude.

### Phase 3 exit criteria

1. ~~`atlas tokens` log scan as a second helper subcommand~~ — done
   in phase 4 below.
2. ~~Default-on~~ — done: no flag, auto-fallback stays forever.

## Phase 4 — tokens log scan

Target: `atlas tokens` re-parses the whole rotated proxy log with
three regexes (`RE_TOKENS` search, `RE_START`/`RE_DONE` match) plus
ANSI/control sanitising of protocol/model on every run.

- `atlas-cli-helper tokens` — new subcommand of the phase-3 helper
  (same stdlib-only binary, no new crate). Input is the exact file
  list `tokens_cli.log_files` resolved (oldest rotation first);
  output is the merged records in first-seen order with raw HH:MM:SS
  seconds, plus request/token/file counts. The client keeps
  `_wallclock` + the stable sort, so date bucketing cannot diverge.
  Numbers travel as raw JSON numbers (normalised decimal text), so
  counts beyond i64 stay exact through Python's json parser.
- The regexes are reproduced by a deterministic matcher, not a regex
  engine: every quantifier junction is forced except
  `rid \s+ (\d+)? \s+ [\d.]+s`, which is enumerated in regex order
  (status run, else status absent with the whitespace split — how
  `rid  8.08s` matches with status None while `rid 8.08s` cannot).
  Python class semantics are exact where std allows (`\s` is the
  `str.isspace` set; `[0-9a-f]`/`[0-9,]` are ASCII). A non-ASCII
  numeric/alphanumeric char matches `\d`/`\w` structurally but
  *taints* the attempt: a tainted match declines with
  `{"__fallback__": true}` (Python's Nd/L* vs Nl/No/mark distinction
  could change the capture), a tainted failure is discarded (Python
  fails there either way), so exotic chars in junk/model names do
  not force a fallback. Invalid UTF-8 (Python reads
  `errors="replace"`), over-long lines/files/numbers also decline.
  Sanitising (OSC/CSI/Fe/lone-ESC alternation order, C0/C1/Cf
  stripping, whitespace collapse, 128-char cap) and universal-newline
  line splitting are reproduced exactly.
- `atlas/bin/tokens_cli.py` — client inside `collect_usage`, always
  attempted; `ATLAS_RUST_CLI_HELPER_BIN` overrides the binary (shared
  with phase 3). Missing/garbage/slow/shape-mismatched helper,
  unsanitised fields, duplicate rids, wrong file count, aware `now`
  — all fall back to the Python reference scan
  (`_collect_usage_python`), so the dashboard is identical either way.
- `scripts/build_rust_sidecars.sh` copy step fixed: it copied from
  `/rust/...` (missing `$REPO_ROOT`/`$bin`), so built binaries never
  landed in `rust/bin/`; now verified to install all three.
- `tests/test_rust_tokens_helper.py` — default-on attempt +
  missing-binary fallback, no-files/aware-now spawn nothing, bad/missing/slow helpers fall back, and (when cargo
  or a prebuilt binary is present) the real helper matches Python
  exactly — UsageData, summary and rendered panel — over regex edge
  lines (status-absent whitespace split, comma-mangled numbers, rid
  length bounds, REQ done lines, duplicate overwrites, huge counts,
  unicode/emoji/exotic-digit models), hostile sanitise fixtures,
  rotations, CRLF/CR/no-final-newline, BOM, and a seeded 600-line
  fuzz; invalid UTF-8 and an Arabic-Indic status digit must decline
  to Python. Parity tests assert the Rust path actually ran, so a
  silent fallback cannot masquerade as parity.

Measured on the VPS against the real proxy log (5.0 MB, ~50k lines,
~7.1k records, warm, spawn + JSON + validation included, output
verified identical): Python ~460 ms median vs Rust ~315 ms — about
1.5x, not an order of magnitude: Python's C regex fails most lines
fast, and the client still pays JSON/validation per record. The win
is CPU headroom on a user-invoked command.

### Phase 4 exit criteria

1. ~~Default-on~~ — done: no flag, auto-fallback stays forever.

## Phase 5 — log-tail backfill + vault search scoring

Inventory of the remaining named hot paths, measured on the VPS
(loaded machine; medians, outputs verified identical where a Rust path
exists), ranked by whether a sidecar spawn can actually win:

| Area | Python cost measured | Verdict |
|---|---|---|
| Operator vault search (`atlas/vault.py::search`, ≤20k chunks) | ~0.95–1.4 s tokenising ~16 MB per query | **Done** — `vaultsearch` below (~2.9× end-to-end incl. payload build + spawn) |
| Dashboard log tail (`log_service.LogTail.backfill`, 4,000 lines) | ~225–485 ms of regex/redact/collapse at boot | **Done** — `logtail` below (~1.3–2.2× end-to-end incl. spawn + JSON + validation) |
| Dashboard session scan | phase 3 | Done; Hermes/OpenCode discovery is JSON/SQLite-shaped and small |
| Operator memory search (`store.memory_search`, ≤1,000 rows) | ~8.5 ms | Not worth it: spawn + JSON of the rows costs more than the scan; stays Python |
| Proxy routing/translation (`translation_pkg`, trim) | ~3 ms token-estimating/trimming 2,000 messages (`len()` is O(1); work is per-block, not per-char) | Not a sidecar: serialising a huge body to a helper loses. The win is raw-bytes serving, which is the phase-2 shadow's future gate, not a batch helper |
| Voice VAD/resample | VAD is client-side + faster-whisper; resample/decode is ffmpeg; conditioning + AUDIO summary are phase 1 | Nothing left server-side worth a spawn (`_pcm16_samples`/`_audio_stats` are NumPy) |
| Config/catalogue (`models.rank`/`filter_relevant`, provider config) | ~11 ms filter+rank of 500 models, cached, occasional | Not worth it: spawn + JSON of the catalogue eats the win |

What shipped (both new subcommands of the existing stdlib-only
`atlas-cli-helper`; no new crate/binary, build script unchanged):

- `atlas-cli-helper logtail` — replicates `LogTail.backfill`'s
  byte-window selection exactly (backward 64 KiB chunks,
  newline/byte caps, first-partial-line drop, last-`max_lines` slice,
  handover offset) plus `_ingest`'s raw entry (RE_GENERIC, redact,
  error-body summarising, `normalize_level`, `_collapse_key`) and
  `parse_line` (start/keyreq/error/warn/done, provider/stream rules).
  Entries carry raw HH:MM:SS seconds; the client applies one
  `_wallclock` snapshot for the batch and the shared record assembly
  (`_ingest_entry`), so state handling cannot diverge. The regex
  junctions are forced except the enumerated backtracks (warn's
  `\s+ (.+)`, done's optional status, redact's bearer group). A line
  with a non-ASCII alphanumeric char (Python `\w`/`\d`/`\b`/case
  questions std cannot answer exactly), invalid UTF-8, or an over-long
  line/digit run declines the whole batch with `{"__fallback__":true}`.
- `dashboard/api/services/log_service.py` — client inside `backfill`,
  always attempted; backfills under 256 lines stay Python (spawn
  overhead would eat the win — a size gate, not a flag);
  `ATLAS_RUST_CLI_HELPER_BIN` overrides the binary. Missing/garbage/
  slow/shape-mismatched helper — including a raw/detail field that
  still matches a secret pattern — falls back to the Python backfill.
  `poll()` is unchanged: incremental lines are few.
- `atlas-cli-helper vaultsearch` — token-overlap scoring for
  `atlas/vault.py::search` over the indexed chunks: `_tokens`
  (`[a-z0-9]{3,}` over `lower()`), overlap, +3 title boost, stable
  ranking. Rows travel length-prefixed raw UTF-8 so the client's
  payload build is memcpy-speed (no JSON escaping of chunk text);
  snippet/citation building stays in Python. A char whose lowercase
  contains an ASCII alphanumeric (İ, K) declines; accented letters and
  emoji are separators in both implementations.
- `dashboard/api/services/atlas/vault.py` — client inside `search`,
  always attempted; chunk sets under 64K chars stay Python (size
  gate, not a flag); same binary override. Bad/missing/
  declining helper or shape-mismatched hits fall back to the Python
  scoring. Indexing and the DB fetch are unchanged.
- `tests/test_rust_logtail_vault.py` — default-on attempt +
  missing-binary fallback, small-input spawns nothing, bad/missing/unredacted helpers fall back, decline markers
  for exotic input, and (when cargo or a prebuilt binary is present)
  real-helper parity: log corpus + window slicing + CRLF/partial tail
  + generated 4,000-line backfill compared on raw/records/errors/
  requests/raw_lines/summary, vault ranking over query shapes plus an
  end-to-end `vault.search` over a >64K-char indexed vault. Parity
  tests assert the Rust path actually ran.

### Phase 5 exit criteria

1. ~~Default-on~~ — done: no flags, auto-fallback stays forever.

## Phase 6 — full TUI (this checkpoint, branch `lane/rust-tui`)

The terminal dashboard itself, not a helper: `rust/crates/atlas-tui/`
(stdlib-only, libc FFI for termios/winsize/poll/localtime, no crates)
owns the terminal — rendering, arrows/Enter/tap (SGR mouse) input,
native harness suspend+launch, full-screen Multi-Chat room — while
data stays Python via `tui/bridge.py`, a JSON-lines bridge reusing the
exact `LocalBackend` (in-process, same SQLite chat/room state, no
dashboard service/account/password) or `AtlasClient` HTTP
(`ATLAS_TUI_URL`) the Textual TUI uses. Room semantics, owner
stamping, mention routing and the sanitised launch env therefore
cannot drift; what moved to Rust is the part Python/Textual was slow
and repaint-heavy at.

- Entry: `atlas tui` runs `rust/bin/atlas-tui` (or a cargo release
  build; `ATLAS_RUST_TUI_BIN` overrides) when present. Missing binary,
  `ATLAS_RUST_TUI=0` / `ATLAS_TUI_PYTHON=1`, spawn failure, or the
  binary exiting 42 (not a tty, `TERM=dumb`, bridge unavailable/died
  before auth) all fall back to the Python/Textual TUI. No cargo on
  the install = Python TUI, complete and supported, as ever.
- Parity: same 7 panes/grouping/theme, sidebar + hints/footer,
  narrow (<110 col) layout, Overview/Providers/Settings/Security
  scrollers, Monitoring table+logs, Chat launcher (Claude/Codex/
  Hermes × New/native Resume picker, suspend → native TUI → return,
  not-found message), Multi-Chat room (identity blocks, tool lines,
  diffs, plan, dedupe, board/rooms overlays, spinner+thinking tail,
  status line, approval card + 1/2/3 + tap buttons, queued messages,
  history, @mention//slash completion, slash commands, Esc
  interrupt/exit), remote login form, 5 s refresh / 2 s room poll,
  cursor/scroll preserved across refreshes. Agent text is
  control-byte-stripped before painting (no terminal-escape
  injection; the Rich-escaping role).
- Minimal output: line-diff screen buffer — idle redraw is 0 bytes,
  a spinner tick repaints only changed lines (bench below).
- `scripts/build_rust_sidecars.sh` also builds/copies `atlas-tui`.
- Tests: 14 cargo unit tests (nav/arrow flow mirroring
  `tests/test_tui.py`, key matrix every pane, launch/approval
  effects, queue/slash/completion, room-render blend, dedupe, key/
  mouse parsing, diff minimality, frames incl. narrow room + tap);
  `tests/test_rust_tui.py` (bridge dispatch/serve, entry fallback
  matrix, health + non-tty exit 42, pty end-to-end: arrows → Chat →
  native harness exec → back → Multi-Chat post → quit).

Measured on the VPS (release build, loaded machine; reproduce with
`atlas-tui --bench`): frame render+diff median ~0.1 ms per shell pane
at 140×42, ~1.0–1.2 ms for the 80×40 room with 80 messages
(re-rendered each frame; caching is the obvious next optimisation if
it ever matters), full frame ~6.4–8.7 KB, idle redraw 0 B. Process
startup and the Python comparison are in the lane report; first data
still waits on the Python bridge boot (service-layer import + DB
init), so the win is instant first frame + input/render cost, not
data latency.

Known parity gaps (honest list):

- The bridge is still Python: a machine with no working Python
  service layer gets the Python TUI fallback, not a standalone Rust
  data path. Reimplementing LocalBackend (SQLite room/chat,
  analytics, log tail) in Rust was deliberately not done — that is
  the drift risk the bridge exists to avoid.
- Textual niceties not reproduced: smooth scrolling/animation,
  text selection/copy via mouse drag, scrollbar widgets, Rich
  markup beyond bold/code/headings/diff colours (tables/links in
  agent text render as plain text), wide-emoji width (counted as 1).
- Login inputs edit at end-of-text only (room composer has full
  cursor editing); completion list cannot be Esc-dismissed without
  leaving the room (it derives from the composer text).
- `/clear` hides up to the current seq (Python clears the widget and
  the timeline can reappear on the next changed refresh); `/status`
  and `/help` write to the status area instead of the timeline.
- Windows: termios FFI is POSIX (Linux first, macOS best-effort);
  on Windows the binary is not built and the Python TUI runs.

### Phase 6 exit criteria (before merge/default)

1. Dogfood on the iPad SSH surface (Termius tap/arrow pad, narrow
   portrait, harness launch/return, room approvals) — the pty test
   proves the mechanics, not the feel.
2. Merge decision is Dominic's; until then this lives on
   `lane/rust-tui` only, nothing deployed.

## Proxy serving daemon — measured, skipped

A long-lived raw-byte Rust daemon serving the proxy SSE loop
(Python keeps HTTP/upstream/headers/accounting, daemon transforms
raw chunks into served bytes + ordered mark/observe/log actions,
default-on with exact Python fallback on failure/decline) was built
and parity-tested on a lane, then measured end-to-end through
`_stream_forward` on the VPS (release binary, warm daemon, bodies
asserted byte-identical; machine under parallel load, load avg
~6.8, so absolute ms are inflated for both sides):

| Scenario | Python median ms/stream | Daemon median ms/stream | Python CPU ms/stream | Daemon-path CPU ms/stream (Python + daemon) |
|---|---|---|---|---|
| Small: 20 frames, 3.4 KiB, 16 KiB chunks | 1.880 | 11.784 | 5.474 | 10.960 + 5.550 |
| Large: 2,000 frames, 327 KiB, 16 KiB chunks | 248.620 | 290.369 | 236.346 | 151.804 + 111.333 |
| Large: 2,000 frames, frame-per-chunk | 395.099 | 3,201.379 | 384.297 | 1,915.127 + 448.000 |

Daemon spawn + first small stream measured 108.96 ms under the same
load; daemon RSS 2.5 MiB (peak 2.7 MiB). The daemon was slower in
every scenario and total CPU was higher in every scenario: IPC
copies of every raw chunk and served byte, plus a sequential
round-trip per upstream chunk, eat the Rust parse win — worst when
a provider flushes per token (frame-per-chunk). The parse loop was
never the user-visible bottleneck (provider network is), so a
serving daemon that does not own the upstream/client sockets is
low-value and high-risk for the live byte path.

**Decision: skip.** The checkpoint that stands is phase 2 above:
shadow analyzer + live tap, flag off by default, Python always
serves. Revisit only if a daemon can own the sockets end-to-end
(full proxy, TLS included) or recorded traffic proves large-chunk
streams dominate enough for the parse win to survive IPC — and
re-measure ms/stream before any default-on.

## Non-goals

- No rewrite of dashboard, proxy routing, providers or onboarding.
  (The TUI front-end moved in phase 6; its data layer did not.)
- No crates until a phase proves stdlib is the bottleneck; every
  dependency is an install-time failure mode on user machines.
- No required Rust toolchain: the installer tries to provide one
  (minimal rustup), but an Atlas install where that fails is still a
  complete, supported install on the Python fallback, forever.
