# Bench: Python baseline vs Rust candidate

Tool: `tests/rust_proxy_parity/bench.py`. Spawned targets on alternate
ports against the mock upstream (fake keys, parity env); live proxy on
8788 is never benched or touched. Workloads: `health`,
`chat-nonstream`, `chat-stream` (mock: 20 chunks x 5ms, ~100ms upstream
floor, so proxy overhead = total minus ~100ms at c=1),
`messages-translated-stream` (Anthropic in, routed nvidia, translated
SSE out, same mock stream). Per cell: TTFB (first body byte) and total
p50/p95/p99, throughput, ok count. Per target: idle RSS, peak RSS
sampled at 20ms, CPU seconds (utime+stime delta).

```bash
# Both, same conditions, quiet box (check loadavg first; bench warns)
python -m tests.rust_proxy_parity.bench --python \
  --rust-bin rust/bin/atlas-proxy \
  --concurrency 1,10,25,50 --requests 100 \
  --out bench.json --markdown bench.md
```

## Python baseline at df7b456 (2026-12-31, this box)

**Contamination warning:** other lanes were compiling Rust throughout
(loadavg 16-19 on 6 vCPU). Latency/throughput/CPU below are an upper
bound under saturation, NOT clean Python numbers; RSS is reliable.
Coordinator must rerun Python+Rust back-to-back on a quiet box before
using latency as a cutover gate. All 1600 requests succeeded.

Spawned Python: idle RSS 59.8 MB, peak 66.1 MB, CPU 100.8s over the run.
Live Python proxy at inventory time: RSS ~77 MB (real key pool, history,
shadow tap), cgroup MemoryCurrent ~61 MB.

| target | workload | conc | ok | ttfb p50/p95 ms | total p50/p95/p99 ms | rps |
|---|---|---:|---:|---|---|---:|
| **python** idle RSS 59.8 MB, peak 66.1 MB, CPU 100.81s | | | | | | |
| python | health | 1 | 100/100 | 2.7/19.23 | 2.7/19.24/47.08 | 161.9 |
| python | health | 10 | 100/100 | 86.84/113.26 | 86.85/113.27/160.36 | 112.8 |
| python | health | 25 | 100/100 | 131.44/461.77 | 131.44/461.78/475.19 | 76.9 |
| python | health | 50 | 100/100 | 97.63/485.07 | 97.64/485.07/519.86 | 77.2 |
| python | chat-nonstream | 1 | 100/100 | 67.28/234.59 | 67.28/234.59/287.32 | 10.8 |
| python | chat-nonstream | 10 | 100/100 | 335.03/735.56 | 335.03/735.58/900.56 | 25.9 |
| python | chat-nonstream | 25 | 100/100 | 791.13/1440.83 | 791.13/1440.83/2258.33 | 26.3 |
| python | chat-nonstream | 50 | 100/100 | 796.85/1221.79 | 796.86/1221.8/1447.89 | 35.2 |
| python | chat-stream | 1 | 100/100 | 85.08/267.18 | 309.3/606.36/882.27 | 2.9 |
| python | chat-stream | 10 | 100/100 | 370.51/917.17 | 966.7/2305.03/2591.16 | 8.7 |
| python | chat-stream | 25 | 100/100 | 899.63/1453.37 | 1950.04/2974.26/3032.69 | 11.3 |
| python | chat-stream | 50 | 100/100 | 1079.04/2642.05 | 2717.98/4841.67/4953.53 | 13.7 |
| python | messages-translated-stream | 1 | 100/100 | 75.12/196.94 | 281.84/615.4/817.15 | 3.1 |
| python | messages-translated-stream | 10 | 100/100 | 256.52/547.36 | 1089.28/1967.19/2477.47 | 8.4 |
| python | messages-translated-stream | 25 | 100/100 | 1218.25/1950.34 | 4251.04/6163.7/6619.04 | 5.5 |
| python | messages-translated-stream | 50 | 100/100 | 5765.61/8427.99 | 10052.81/13772.77/14110.39 | 4.5 |

Reading the shape (even contaminated): health is cheap at c=1
(p50 2.7ms) and degrades with concurrency, so the event loop / GIL is
the ceiling, not the network. Translated messages streaming is the
most expensive path at high concurrency (per-frame Python translation
plus shadow tap subprocess comparisons). Those are the two places Rust
should win biggest; if it does not, something is wrong.

## Gates for the coordinator rerun

- Same box, loadavg < core count, Python and Rust in one bench run.
- Rust idle RSS target: well under Python 60 MB (dashboard Rust is
  ~35 MB RSS live; proxy should be comparable or less).
- Rust chat-stream total p50 at c=25/50 and translated-stream p95:
  materially below Python; TTFB overhead over mock floor in low ms.
- Zero errors at c=50 on every workload (free-tier semaphore is 25:
  c=50 streams queue upstream-side by design, they must not error).
- CPU seconds for the full run: Rust a fraction of Python.
