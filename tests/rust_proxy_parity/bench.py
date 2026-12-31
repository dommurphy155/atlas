"""Bench Python vs Rust proxy against the mock upstream.

Measures, per workload x concurrency: TTFB (first body byte), total time,
p50/p95/p99, throughput, errors; per target: idle RSS, peak RSS sampled
during the run, CPU seconds consumed (utime+stime delta from /proc).
Workloads: chat-nonstream, chat-stream (mock: 20 chunks x 5ms, so ~100ms
upstream floor; proxy overhead is total minus that floor), health.

  python -m tests.rust_proxy_parity.bench --python \
      --rust-bin rust/bin/atlas-proxy --concurrency 1,10,25,50 \
      --requests 100 --out bench.json --markdown bench.md
  python -m tests.rust_proxy_parity.bench --python --concurrency 1,10,25
  python -m tests.rust_proxy_parity.bench \
      --target live=http://127.0.0.1:8788 --target-pid live=1234

Spawned targets get the parity env (mock upstream, fake keys, alternate
port): the live proxy on 8788 is never touched. --target benches an
already-running proxy as-is (real upstream if that is what it points at:
only use with a mock-backed instance for comparable numbers).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.rust_proxy_parity import common, mock_upstream
else:
    from . import common, mock_upstream

WORKLOADS = {
    "health": ("GET", "/health", None),
    "chat-nonstream": ("POST", "/v1/chat/completions", {
        "model": "mock-model",
        "messages": [{"role": "user", "content": "MOCK:bench-nonstream"}]}),
    "chat-stream": ("POST", "/v1/chat/completions", {
        "model": "mock-model", "stream": True,
        "messages": [{"role": "user", "content": "MOCK:bench"}]}),
    "messages-translated-stream": ("POST", "/v1/messages", {
        "model": "mock-model", "max_tokens": 64, "stream": True,
        "_atlas_route": {"provider": "nvidia", "model": "mock-model"},
        "messages": [{"role": "user", "content": "MOCK:bench"}]}),
}


def percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1,
              max(0, int(round(pct / 100 * (len(ordered) - 1)))))
    return ordered[idx]


def rss_kb(pid):
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def cpu_seconds(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1] \
            .split()
        ticks = int(fields[11]) + int(fields[12])  # utime + stime
        return ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def one_request(base, workload):
    method, path, payload = WORKLOADS[workload]
    u = urlparse(base)
    body = json.dumps(payload).encode() if payload else None
    headers = {"Content-Type": "application/json"} if body else {}
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=60)
    t0 = time.perf_counter()
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        first = resp.read1() if hasattr(resp, "read1") else resp.read(1)
        ttfb = time.perf_counter() - t0
        total_bytes = len(first or b"")
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total_bytes += len(chunk)
        return {"status": resp.status, "ttfb_ms": ttfb * 1000,
                "total_ms": (time.perf_counter() - t0) * 1000,
                "bytes": total_bytes, "error": None}
    except Exception as exc:
        return {"status": None, "ttfb_ms": None,
                "total_ms": (time.perf_counter() - t0) * 1000,
                "bytes": 0, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        conn.close()


def run_workload(base, workload, concurrency, requests):
    # Warmup (connection pools, prewarm, JIT/import paths).
    for _ in range(min(5, requests)):
        one_request(base, workload)
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(
            lambda _: one_request(base, workload), range(requests)))
    wall = time.perf_counter() - t0
    ok = [r for r in results if r["status"] == 200]
    ttfb = [r["ttfb_ms"] for r in ok]
    total = [r["total_ms"] for r in ok]
    return {
        "workload": workload, "concurrency": concurrency,
        "requests": requests, "ok": len(ok),
        "errors": [r["error"] or f"HTTP {r['status']}"
                   for r in results if r["status"] != 200][:5],
        "wall_s": round(wall, 3),
        "throughput_rps": round(len(ok) / wall, 1) if wall else None,
        "ttfb_ms": {k: round(v, 2) if v is not None else None for k, v in
                    (("p50", percentile(ttfb, 50)),
                     ("p95", percentile(ttfb, 95)),
                     ("p99", percentile(ttfb, 99)),
                     ("mean", statistics.mean(ttfb) if ttfb else None))},
        "total_ms": {k: round(v, 2) if v is not None else None
                     for k, v in
                     (("p50", percentile(total, 50)),
                      ("p95", percentile(total, 95)),
                      ("p99", percentile(total, 99)),
                      ("mean", statistics.mean(total) if total else None))},
        "bytes_mean": round(statistics.mean(
            [r["bytes"] for r in ok]), 1) if ok else None,
    }


def bench_target(name, base, pid, workloads, concurrencies, requests):
    idle_rss = rss_kb(pid) if pid else None
    cpu0 = cpu_seconds(pid) if pid else None
    peak = {"kb": idle_rss or 0}
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            if pid:
                kb = rss_kb(pid)
                if kb:
                    peak["kb"] = max(peak["kb"], kb)
            stop.wait(0.02)

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()
    rows = []
    try:
        for workload in workloads:
            for conc in concurrencies:
                row = run_workload(base, workload, conc, requests)
                rows.append(row)
                print(f"{name} {workload} c={conc}: "
                      f"ttfb p50={row['ttfb_ms']['p50']}ms "
                      f"total p50={row['total_ms']['p50']}ms "
                      f"p95={row['total_ms']['p95']}ms "
                      f"{row['throughput_rps']} rps ok={row['ok']}/"
                      f"{row['requests']}")
    finally:
        stop.set()
        thread.join(timeout=2)
    cpu1 = cpu_seconds(pid) if pid else None
    return {"name": name, "base": base, "pid": pid,
            "idle_rss_mb": round(idle_rss / 1024, 1) if idle_rss else None,
            "peak_rss_mb": round(peak["kb"] / 1024, 1) if peak["kb"] else None,
            "cpu_s": round(cpu1 - cpu0, 3)
                     if cpu0 is not None and cpu1 is not None else None,
            "rows": rows}


def to_markdown(report):
    lines = ["| target | workload | conc | ok | ttfb p50/p95 ms | "
             "total p50/p95/p99 ms | rps |",
             "|---|---|---:|---:|---|---|---:|"]
    for target in report["targets"]:
        lines.append(f"| **{target['name']}** idle RSS "
                     f"{target['idle_rss_mb']} MB, peak "
                     f"{target['peak_rss_mb']} MB, CPU {target['cpu_s']}s "
                     f"| | | | | | |")
        for r in target["rows"]:
            lines.append(
                f"| {target['name']} | {r['workload']} | "
                f"{r['concurrency']} | {r['ok']}/{r['requests']} | "
                f"{r['ttfb_ms']['p50']}/{r['ttfb_ms']['p95']} | "
                f"{r['total_ms']['p50']}/{r['total_ms']['p95']}/"
                f"{r['total_ms']['p99']} | {r['throughput_rps']} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", action="store_true")
    ap.add_argument("--rust-bin")
    ap.add_argument("--rust-cmd")
    ap.add_argument("--target", action="append", default=[],
                    help="name=http://127.0.0.1:PORT (already running)")
    ap.add_argument("--target-pid", action="append", default=[],
                    help="name=pid for RSS/CPU of a --target")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--concurrency", default="1,10,25,50")
    ap.add_argument("--requests", type=int, default=100)
    ap.add_argument("--workloads",
                    default="health,chat-nonstream,chat-stream,"
                            "messages-translated-stream")
    ap.add_argument("--out")
    ap.add_argument("--markdown")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    concurrencies = [int(x) for x in args.concurrency.split(",") if x]
    workloads = [x for x in args.workloads.split(",") if x]
    pids = dict(kv.split("=", 1) for kv in args.target_pid)

    mock_server = mock_upstream.serve(0)
    mock_port = mock_server.server_address[1]
    spawned, targets = [], []
    try:
        if args.python:
            port = common.free_port()
            proc = common.spawn_python(repo, mock_port, port)
            spawned.append(proc)
            targets.append(("python", f"http://127.0.0.1:{port}", proc.pid))
        if args.rust_bin or args.rust_cmd:
            port = common.free_port()
            proc = common.spawn_rust(repo, mock_port, port,
                                     rust_bin=args.rust_bin,
                                     rust_cmd=args.rust_cmd)
            spawned.append(proc)
            targets.append(("rust", f"http://127.0.0.1:{port}", proc.pid))
        for spec in args.target:
            name, base = spec.split("=", 1)
            targets.append((name, base,
                            int(pids[name]) if name in pids else None))
        if not targets:
            ap.error("no target: --python/--rust-bin/--rust-cmd/--target")
        load = os.getloadavg()
        if load[0] > (os.cpu_count() or 1):
            print(f"WARNING: loadavg {load} on {os.cpu_count()} cores; "
                  "numbers are contaminated, rerun on a quiet box")
        report = {"loadavg_start": load, "cpu_count": os.cpu_count(),
                  "mock_port": mock_port, "requests_per_cell":
                  args.requests, "targets": [
                      bench_target(name, base, pid, workloads,
                                   concurrencies, args.requests)
                      for name, base, pid in targets]}
        print(to_markdown(report))
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
        if args.markdown:
            Path(args.markdown).write_text(to_markdown(report))
        bad = any(r["ok"] != r["requests"]
                  for t in report["targets"] for r in t["rows"])
        return 1 if bad else 0
    finally:
        for proc in spawned:
            proc.stop()
        mock_server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
