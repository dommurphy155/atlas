# Phase 6: Frontend WASM kernels, measured

Status: measured, nothing shipped. `rust/crates/atlas-dashboard/src/phase6.rs`
holds pure-std bench kernels and an empty `routes()`. No WASM is built,
served, lazy-loaded or wired into React. Ship rule from `PLAN.md`: a kernel
ships only if it beats JS by 5ms+ on a realistic payload on iPad-class
hardware, adds under 50KB brotli, lazy loads, and keeps a JS fallback.

## Verdict up front

No kernel ships now. Three of four candidates fail the 5ms rule outright.
Diff is the only candidate that clears 5ms, and only at 300-500 line
both-sides payloads on a contended VPS under Node, not on an iPad, with
bundle size and boundary cost unproven, and with cheaper JS fixes
available first (see Diff). Re-measure diff on a real iPad after those JS
fixes; ship nothing on these numbers alone.

| Candidate | Realistic payload | JS median | Rust native median | Saving | Verdict |
| --- | --- | ---: | ---: | ---: | --- |
| Markdown | 20KB message | 0.92ms | 0.31ms | 0.61ms | No |
| Markdown | 100KB transcript chunk | 3.48ms | 1.68ms | 1.80ms | No |
| Diff (LCS) | 200 lines a side | 2.58ms | not separately run, see below | under 5ms at this size in JS alone | No at typical size |
| Diff (LCS) | 500 lines a side | 23.1ms | 2.71ms | about 20ms | Only candidate, conditional |
| Client search | 800 sessions/models, 1 query | 0.14ms | 0.08ms | 0.06ms | No |
| Frame JSON parse | 2KB frame | 0.0045ms | 0.0050ms scan | none, JS wins | No |
| Frame JSON parse | 64KB frame | 0.052ms | 0.143ms scan | none, JS wins | No |
| Frame burst | 100 x 2KB frames | 0.44ms | 1.01ms scan | none, JS wins | No |

## Blocker: no wasm32 target on the VPS

Checked 2026-12-31: `rustup target list --installed` shows only
`x86_64-unknown-linux-gnu`. No `wasm32-unknown-unknown` std, no
`wasm-pack`, no `wasm-bindgen` CLI. Installing a target was not done: it
changes the shared toolchain while other lanes are building, and this
phase is measurement prep, not toolchain surgery.

So the bench is native Rust kernels (extracted verbatim from `phase6.rs`
between the `BENCH-KERNELS` markers, `rustc -O`) against Node v24 JS
equivalents, same deterministic payloads, checksums/counts verified equal
where the shapes match (diff ctx/del/add, search hits, frame seq, markdown
block count). Caveats that all push against WASM, stated plainly:

- Native x86 Rust is faster than the same code as WASM, typically by
  roughly 1.2-2x for this kind of loop. Rust numbers here are a ceiling,
  not a WASM prediction.
- Node V8 on the VPS is not Safari JavaScriptCore on Dominic's iPad.
  Absolute ms will differ on device; ratios are the usable signal.
- The box was contended (load average about 3-4.2, parallel lanes
  compiling). Medians of 7 rounds, mins reported in the raw runs. Treat
  absolute values as inflated for both sides.
- Boundary costs are excluded everywhere: copying strings into WASM
  memory, copying results back, JS glue, instantiation. For search and
  frame parse the boundary alone would eat the entire saving.
- JS markdown bench builds an HTML string, not React nodes or DOM. The
  shipped `Markdown.tsx` also pays React element creation, which a WASM
  kernel returning markup cannot remove without innerHTML (which the
  current design deliberately avoids for CSP/injection safety).

## Bundle projection (unverified)

Without a wasm32 target there is no measured bundle, and nobody should
claim the 50KB brotli rule is met. Projection only: a std+alloc Rust
cdylib at opt-z, LTO, panic-abort, stripped, usually lands in the tens of
KB brotli for a single small kernel, plausibly straddling the 50KB line;
all four kernels plus wasm-bindgen glue would very likely exceed it. A
diff-only kernel written no_std-style (caller-provided buffers, no
String/Vec formatting) is the only shape with a credible under-50KB
story. That is a design constraint for any future diff kernel, not a
measurement.

## Per candidate

### Markdown: No

Payloads: repeated realistic assistant-message unit (headings, bold/code/
link/italic, bullets, table, fenced code, quote) to 20KB (one long
message) and 100KB (transcript chunk nobody renders as one message).
Saving 0.6ms / 1.8ms, both under the 5ms rule before WASM slowdown and
boundary copy. `Markdown` is already `memo()`-ised in the shipped code,
so this cost is paid once per message change, not per frame. Streaming
re-render is bounded by React/DOM, not block scanning.

### Diff: only candidate, conditional, JS fixes first

`dashboard/web/src/pages/chat/diff.ts` `lineDiff` is LCS with a 600-line
cap per side, then del-all/add-all fallback. JS medians by size (Node,
contended box): 50 lines 0.28ms, 100 lines 1.32ms, 200 lines 2.58ms,
300 lines 7.70ms, 400 lines 14.2ms, 500 lines 23.1ms, 590 lines 36.2ms.
Rust native at 500 lines: 2.71ms. A flat `Uint32Array` DP in JS did not
fix it (21.1ms at 500), so the gap is not just array-of-arrays layout.
Above the cap both sides are cheap (2000 lines: JS 0.14ms, Rust 0.63ms
including checksum work JS did not do).

Why this still does not ship today:

1. Typical edit payloads are the changed region, not 500 lines a side.
   At 200 lines JS alone is about 2.6ms, so no 5ms saving exists to take.
   The win only appears in the 300-600 line worst-case band.
2. `parseDiff(call)` is called unmemoised on every `ActivityRow` render.
   Memoising by call identity, or parsing only when the row is opened,
   removes repeated cost entirely in JS with zero bundle. Do that first,
   then see if a real payload still hurts.
3. Common prefix/suffix trimming before LCS, or a Myers diff, would
   collapse most real edits in JS. The bench payload changes every 12th
   line specifically so trimming cannot help; real edits are usually
   clustered.
4. Return shape: 500 diff lines crossing the WASM boundary as JS strings
   is the expensive part wasm-bindgen does badly. A kernel would need to
   return a compact kind/offset buffer JS slices against the original
   text. Unbuilt, unmeasured.
5. No iPad Safari number, no bundle number. Both are ship-rule inputs.

Re-measure trigger: after JS memoisation, if a real transcript on the
iPad still shows a diff render over about 8ms, bench a no_std diff kernel
on device with boundary and bundle included.

### Client search: No

800 items (500 session titles, 300 model ids), query `nemotron`, 132
hits, index 46KB. Shipped shape (`toLowerCase().includes()` per item):
0.142ms. Rust resident-index scan: 0.085ms. Pre-lowering the JS list once
and reusing it: 0.076ms, beating Rust with no boundary, no bundle, and
correct unicode lowering (the Rust kernel is ASCII-only; titles can
contain unicode, so a real version needs a JS fallback path anyway).
Per-keystroke cost is already far below frame budget. Fix is pre-lower
in JS if it ever shows in a profile.

### Frame JSON parse: No

`JSON.parse` in V8 is native and fast: 0.0045ms at 2KB, 0.052ms at 64KB,
0.44ms for a 100-frame burst. The Rust kernel is only a partial scan
(type/seq extraction plus balance check, no object materialisation) and
still loses. It is also not a drop-in: the UI needs the full parsed
frame, so JS `JSON.parse` would still run after any WASM pre-scan.
Dead end, do not revisit unless frame shapes change radically.

## Reproducing

Kernels live in `phase6.rs` between `BENCH-KERNELS-BEGIN/END`, pure std.
Extract, strip `pub(crate)`, `include!` from a bench main, `rustc -O`.
JS equivalents mirror the shipped algorithms (`diff.ts` lineDiff verbatim
in shape, search as shipped, `JSON.parse`, markdown block scan with the
shipped inline regex). Payloads are deterministic and identical on both
sides; the run on 2026-12-31 used Node v24.22.2 and rustc 1.101.0 on the
VPS under load average about 3-4.2. A quiet-box or on-device rerun should
replace these numbers before any ship decision.
