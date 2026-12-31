# Atlas Rust Dashboard Daemon: Python Baseline

Measured 2026-12-31 12:17:50 to 12:20:56 UTC on Dominic's VPS
(`vmi3208979`, 6 vCPU, 11,960 MiB RAM), against the live Python dashboard
on `127.0.0.1:8080`. Branch `feat/rust-dashboard-daemon` at `67742c1`;
the branch diff against main at measurement time was only
`docs/rust-dashboard/SPEC.md` and `PLAN.md`, so the live code measured is
the main dashboard code. Live process: `python -m dashboard.api.main`
(PID 448528, Python 3.12.3, about 30 minutes uptime at bench start,
already warmed by real use, not a cold idle start). Proxy on 8788 is
excluded from every number below except where stated.

## Read this first: the box was busy

This is a live-under-load baseline, not a quiet-box benchmark. Load
average rose from 3.99 / 1.74 / 1.46 at bench start to 7.13 / 4.72 / 2.71
at the end, with a parallel `cargo` / `cc1` compile and the usual agent
processes competing for the same 6 vCPUs. Latencies below therefore mix
Python dashboard cost with CPU contention, and the two cannot be
separated from this run alone. The minimum latencies (3.7 to 8.9 ms)
are the closest thing to a floor here.

Before any cutover comparison, rerun this exact harness either on a
quiet box (load average under 1) or against an isolated instance on an
alternate port with seeded data, for Python and Rust back to back. The
RAM numbers and the contract notes are solid as measured; the latency
numbers are an upper bound under contention, and the Rust daemon must
beat them under the same conditions, not just on a quieter day.

## Method

- Read-only GETs over loopback only. No cookies sent, no auth body
  recorded (read and discarded, byte count only), no writes, no restart,
  live service untouched.
- Client: Python `http.client` on the same box, so client CPU is
  included in every timing. Timing runs from request start to response
  body fully read. Wire bytes are compressed bytes as received.
- Primary run: one persistent connection, endpoints round-robin
  interleaved so load drift hits every endpoint evenly, 20 warmup
  rounds, then 300 measured rounds per endpoint (2,100 requests).
- Secondary runs: fresh TCP connection per request (100 per endpoint),
  and light concurrency (10 clients, 30 requests each, own connection).
- Percentiles use linear interpolation. `Accept-Encoding: br, gzip`
  sent except where a row says identity.
- 3,500 measured requests total. Every response had the expected
  status: 200 everywhere except the conditional row, 304 on all 300.
  Zero errors, zero timeouts.

Endpoints and payloads at bench time:

| Endpoint | Raw size | Wire size | Encoding | Cache contract observed |
| --- | ---: | ---: | --- | --- |
| `GET /api/health` | n/a | 68 B | gzip | none |
| `GET /api/auth/status` (unauthenticated) | n/a | 86 B | gzip | `private, max-age=0, must-revalidate`, ETag, `Vary: Cookie, Accept-Encoding` |
| `GET /` (index.html) | 1,673 B | 521 B | br | `no-cache, must-revalidate`, ETag |
| `GET /assets/index-D1mBcikq.js` | 234,544 B | 79,305 B | br | `public, max-age=31536000, immutable`, ETag |
| `GET /assets/Chat-Bu5vTyvI.js` | 223,114 B | 60,512 B | br | `public, max-age=31536000, immutable`, ETag |

Note for parity: JSON responses gzip even when br is offered, static
assets serve precompressed br. Asset hashes above are the dist build
current at bench time; record new hashes and sizes if the dist changes
before the Rust comparison run.

## Latency: persistent connection, sequential (primary)

300 requests per row, round-robin interleaved.

| Endpoint | p50 ms | p95 ms | p99 ms | Mean ms | Min ms | Max ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Health | 12.2 | 106.4 | 312.0 | 36.0 | 3.7 | 1,055.5 |
| Auth status | 34.4 | 202.4 | 336.7 | 68.2 | 8.9 | 1,262.9 |
| Static index | 21.7 | 164.0 | 368.2 | 49.1 | 5.4 | 454.6 |
| Static main JS (br) | 38.2 | 207.8 | 369.7 | 62.4 | 6.4 | 504.4 |
| Static Chat JS (br) | 28.2 | 198.6 | 388.3 | 57.3 | 5.6 | 787.5 |
| Static Chat JS (identity) | 31.0 | 188.6 | 306.3 | 59.3 | 6.9 | 842.7 |
| Static Chat JS (ETag 304) | 11.4 | 83.3 | 173.3 | 26.9 | 4.0 | 290.5 |

Sequential throughput implied by mean latency is roughly 15 to 28
requests per second per endpoint under this load (37 for the 304 row).
Brotli versus identity for the Chat chunk made no meaningful latency
difference here: serving the precompressed file and serving the raw
file cost about the same, which points at framework, middleware and
contention cost rather than transfer size at loopback speeds.

## Latency: fresh connection per request

100 requests per row. Adds TCP accept and connection setup to the
persistent numbers.

| Endpoint | p50 ms | p95 ms | p99 ms | Mean ms |
| --- | ---: | ---: | ---: | ---: |
| Health | 17.2 | 240.2 | 765.2 | 61.0 |
| Auth status | 36.8 | 292.0 | 747.6 | 87.1 |
| Static index | 23.7 | 244.9 | 317.0 | 54.6 |
| Static main JS (br) | 20.9 | 378.1 | 600.0 | 79.4 |
| Static Chat JS (br) | 22.3 | 185.4 | 271.7 | 53.8 |

## Latency: 10 concurrent clients

300 requests per row (10 clients x 30). Throughput is wall-clock
requests per second for the whole row.

| Endpoint | p50 ms | p95 ms | p99 ms | Mean ms | Throughput req/s |
| --- | ---: | ---: | ---: | ---: | ---: |
| Health | 211.1 | 1,012.3 | 1,451.9 | 331.3 | 29 |
| Auth status | 352.5 | 814.6 | 1,052.4 | 399.4 | 24 |
| Static main JS (br) | 417.7 | 1,233.1 | 1,877.1 | 513.4 | 19 |

Concurrency bought almost no throughput over sequential requests and
p50 latency scaled roughly tenfold, which is the signature of an
effectively serial bottleneck (single uvicorn worker plus GIL) on an
already saturated box. This is the row where a Rust daemon should show
its clearest win, and the same 10 x 30 shape must be used to prove it.

## RAM

Dashboard process only, from `/proc/<pid>/status` and `smaps_rollup`.
RSS is resident set size; PSS is proportional set size, the fairer
number when libraries are shared with other Python processes.

| Sample point | RSS MiB | PSS MiB | Threads |
| --- | ---: | ---: | ---: |
| Bench start | 95.4 | 78.9 | 9 |
| After warmup | 95.4 | 79.4 | 9 |
| Mid primary run | 95.6 | 76.2 | 9 |
| After primary run (2,100 requests) | 96.0 | 80.0 | 9 |
| End of bench (after concurrency) | 102.7 | 82.7 | 20 |

- Sequential load moved RSS by only about 0.6 MiB across 2,100
  requests: no leak signal in this window.
- The concurrent phase grew the threadpool from 9 to 20 threads and
  RSS by about 6.7 MiB. Virtual size roughly doubled (625 MiB to
  1,277 MiB) on thread stacks; that is address space, not RAM.
- Correction to the spec estimate: `SPEC.md` says dashboard RAM is
  roughly 170 MB. Measured live RSS is 95 to 103 MiB (PSS 76 to
  83 MiB). The Rust target of 30 to 60 MB is still a real saving, but
  it is a saving against about 100 MiB, not 170 MB. Update the spec
  expectation accordingly.
- Excluded for context: the Python proxy process was 75.6 MiB RSS
  (60.2 MiB PSS) at bench start. It stays Python in this branch and
  is not part of the daemon comparison.
- Dashboard CPU during the 108.2 s primary run was 75.5 s of CPU time,
  but that includes live traffic and background tasks (operator
  watcher, WebSockets, agent supervision), so it must not be quoted
  as per-request bench cost. Lifetime average at bench end was 3:00
  CPU over 33:24 uptime, about 9 percent of one core.

## What this baseline does and does not cover

Covered, as tasked: health, static serving (index, two JS chunks,
identity versus br, ETag 304), unauthenticated auth status, RAM, all
read-only against the live Python dashboard.

Not covered, needed before cutover per `PLAN.md` Phase 7: authenticated
read APIs (sessions, models, overview, monitor), WebSocket frame
latency, agent switching time, Chat tab open time, RAM under a long
stream, and a quiet-box or isolated-instance rerun of everything above
for Python and Rust back to back with the same harness, same dist
assets and same data.
