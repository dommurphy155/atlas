#!/usr/bin/env python3
"""Phase 7 bench + rollback drill for the Rust dashboard daemon.

Bench: read-only GETs against a dashboard base URL, p50/p95/p99 per route,
plus RSS/PSS of a pid. No writes, no cookies unless you pass --cookie-env
naming an env var (value is never printed). Port 8080 (live) requires
--i-know-this-is-live so a stray copy-paste cannot load the live service.

Rollback drill: Rust -> Python -> Rust on the SAME temp data dir, alternate
port only. Refuses live ports (8080/8788), refuses any data root outside
/tmp, refuses a non-empty root. It never touches systemd, the live data
dir, or the live .env: every path is pinned inside the temp root exactly
like contract/harness.py seed_env, and the proxy URL points at a dead port.
With --dry-run it prints the plan and starts nothing.

Examples:
  .venv/bin/python docs/rust-dashboard/bench.py bench \
      --base-url http://127.0.0.1:18099 --pid <pid> --n 100
  .venv/bin/python docs/rust-dashboard/bench.py bench \
      --base-url http://127.0.0.1:18099 --route /api/health \
      --route /api/auth/status --json
  .venv/bin/python docs/rust-dashboard/bench.py rollback-drill --dry-run
  .venv/bin/python docs/rust-dashboard/bench.py rollback-drill \
      --root /tmp/atlas-rollback-drill --port 18123 \
      --rust-bin rust/target/release/atlas-dashboard
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

DEFAULT_ROUTES = [
    "/api/health",
    "/api/auth/status",
    "/",
]
LIVE_PORTS = {8080, 8788}


def pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def proc_mem(pid: int) -> dict:
    """RSS/PSS/threads from /proc. PSS needs smaps_rollup (same-user ok)."""
    out: dict = {"pid": pid}
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                out["rss_kib"] = int(line.split()[1])
            elif line.startswith("Threads:"):
                out["threads"] = int(line.split()[1])
    except OSError as e:
        out["error"] = f"status: {e}"
        return out
    try:
        for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                out["pss_kib"] = int(line.split()[1])
    except OSError:
        out["pss_kib"] = None
    return out


class Client:
    def __init__(self, base: str, cookie: str | None, timeout: float):
        u = urllib.parse.urlparse(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise SystemExit(f"bad --base-url: {base!r}")
        self.scheme, self.host = u.scheme, u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.prefix = u.path.rstrip("/")
        self.cookie, self.timeout = cookie, timeout
        self.conn: http.client.HTTPConnection | None = None

    def get(self, route: str) -> tuple[int, int]:
        """One GET on a persistent connection. Returns (status, body bytes).
        Body is read and discarded, never recorded."""
        path = self.prefix + route
        headers = {"Accept-Encoding": "br, gzip", "User-Agent": "atlas-bench/1"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        for attempt in (0, 1):
            try:
                if self.conn is None:
                    cls = (http.client.HTTPSConnection if self.scheme == "https"
                           else http.client.HTTPConnection)
                    self.conn = cls(self.host, self.port, timeout=self.timeout)
                self.conn.request("GET", path, headers=headers)
                resp = self.conn.getresponse()
                body = resp.read()
                if resp.will_close:
                    self.conn.close()
                    self.conn = None
                return resp.status, len(body)
            except (OSError, http.client.HTTPException):
                if self.conn is not None:
                    self.conn.close()
                    self.conn = None
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")


def bench_route(client: Client, route: str, n: int, warmup: int) -> dict:
    for _ in range(warmup):
        client.get(route)
    times: list[float] = []
    statuses: dict[str, int] = {}
    sizes: set[int] = set()
    errors = 0
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            status, size = client.get(route)
        except (OSError, http.client.HTTPException):
            errors += 1
            continue
        times.append((time.perf_counter() - t0) * 1000.0)
        statuses[str(status)] = statuses.get(str(status), 0) + 1
        sizes.add(size)
    times.sort()
    return {
        "route": route, "n": len(times), "errors": errors,
        "statuses": statuses, "body_bytes": sorted(sizes),
        "p50_ms": round(pct(times, 0.50), 3),
        "p95_ms": round(pct(times, 0.95), 3),
        "p99_ms": round(pct(times, 0.99), 3),
        "mean_ms": round(statistics.fmean(times), 3) if times else None,
        "min_ms": round(times[0], 3) if times else None,
        "max_ms": round(times[-1], 3) if times else None,
    }


def bench_concurrent(base: str, route: str, cookie: str | None,
                     clients: int, per_client: int, timeout: float) -> dict:
    """Light concurrency: each thread owns a connection. This is the shape
    where BASELINE.md showed Python saturating; keep it identical for Rust."""
    results: list[dict] = []
    lock = threading.Lock()

    def worker() -> None:
        c = Client(base, cookie, timeout)
        r = bench_route(c, route, per_client, 2)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(clients)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    total = sum(r["n"] for r in results)
    return {
        "route": route, "clients": clients, "per_client": per_client,
        "requests": total, "errors": sum(r["errors"] for r in results),
        "wall_s": round(wall, 3),
        "req_per_s": round(total / wall, 1) if wall else None,
        "client_p50_ms": [r["p50_ms"] for r in results],
        "client_p95_ms": [r["p95_ms"] for r in results],
    }


def cmd_bench(args: argparse.Namespace) -> int:
    u = urllib.parse.urlparse(args.base_url)
    port = u.port or (443 if u.scheme == "https" else 80)
    if port in LIVE_PORTS and not args.i_know_this_is_live:
        raise SystemExit(
            f"refusing to bench port {port} (live) without "
            "--i-know-this-is-live; use an alternate port instance")
    cookie = None
    if args.cookie_env:
        cookie = os.environ.get(args.cookie_env)
        if not cookie:
            raise SystemExit(f"--cookie-env {args.cookie_env} is not set")
    routes = args.route or DEFAULT_ROUTES
    for r in routes:
        if not r.startswith("/"):
            raise SystemExit(f"route must start with /: {r!r}")
    report: dict = {
        "base_url": args.base_url, "n_per_route": args.n,
        "warmup": args.warmup, "loadavg": [round(x, 2) for x in os.getloadavg()],
        "mem_before": proc_mem(args.pid) if args.pid else None,
        "routes": [],
    }
    client = Client(args.base_url, cookie, args.timeout)
    # Round-robin interleaved in blocks so load drift hits routes evenly is
    # overkill here; sequential per route matches the rerun instructions in
    # PHASE7-BENCH-ROLLBACK.md (same harness, back to back, quiet box).
    for route in routes:
        report["routes"].append(bench_route(client, route, args.n, args.warmup))
    if args.concurrency > 1:
        report["concurrency"] = [
            bench_concurrent(args.base_url, r, cookie, args.concurrency,
                             args.concurrency_n, args.timeout)
            for r in routes
        ]
    report["mem_after"] = proc_mem(args.pid) if args.pid else None
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"base={args.base_url} n={args.n} warmup={args.warmup} "
              f"loadavg={report['loadavg']}")
        print(f"{'route':40} {'p50':>9} {'p95':>9} {'p99':>9} {'mean':>9} "
              f"{'status':>14} bytes")
        for r in report["routes"]:
            print(f"{r['route']:40} {r['p50_ms']:9.3f} {r['p95_ms']:9.3f} "
                  f"{r['p99_ms']:9.3f} {r['mean_ms']:9.3f} "
                  f"{str(r['statuses']):>14} {r['body_bytes']} "
                  f"errors={r['errors']}")
        for c in report.get("concurrency", []):
            print(f"concurrent {c['route']} clients={c['clients']} "
                  f"req/s={c['req_per_s']} errors={c['errors']} "
                  f"client_p50={c['client_p50_ms']}")
        if args.pid:
            print(f"mem before={report['mem_before']}")
            print(f"mem after ={report['mem_after']}")
    return 0 if all(r["errors"] == 0 for r in report["routes"]) else 1


# --------------------------------------------------------------------------
# Rollback drill (temp only)
# --------------------------------------------------------------------------

def drill_env(root: Path, port: int) -> dict[str, str]:
    """Pin every path inside root, mirroring contract/harness.py seed_env.
    DASHBOARD_PORT goes in the seed .env because dashboard/api/config.py
    reads the env file before the process env."""
    env = {
        "HOME": str(root / "home"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "ATLAS_DATA_DIR": str(root / "atlas-data"),
        "DASHBOARD_DATA_DIR": str(root / "dashboard"),
        "ATLAS_ENV_FILE": str(root / ".env"),
        "DASHBOARD_WEB_DIST": str(root / "dist"),
        "DASHBOARD_ALLOWED_HOSTS": "localhost,127.0.0.1,::1",
        "DASHBOARD_PUBLIC_TLS": "0",
        "DASHBOARD_PORT": str(port),
        "DASHBOARD_HOST": "127.0.0.1",
        "ATLAS_PROXY_URL": "http://127.0.0.1:9",  # dead: never the live proxy
        "PATH": "/usr/bin:/bin",
    }
    return env


def seed_root(root: Path, port: int) -> None:
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"drill root {root} is not empty; use a fresh dir")
    for rel in ("home", "atlas-data", "dashboard", "dist/assets",
                "xdg-data", "xdg-config", "xdg-cache"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "dist/index.html").write_text(
        "<!doctype html><title>Rollback drill</title><div id=root></div>\n")
    (root / "dist/assets/app.js").write_text("console.log('drill');\n")
    (root / ".env").write_text(
        f"LISTEN_HOST=127.0.0.1\nLISTEN_PORT=8788\nDASHBOARD_PORT={port}\n")


def wait_health(port: int, proc: subprocess.Popen, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = "no attempt"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"server exited early rc={proc.returncode}")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            if resp.status == 200:
                return {"status": 200, "bytes": len(body)}
            last = f"status {resp.status}"
        except OSError as e:
            last = str(e)
        time.sleep(0.25)
    raise SystemExit(f"health check timed out on port {port}: {last}")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def db_state(root: Path) -> dict:
    db = root / "dashboard" / "atlas.db"
    if not db.exists():
        return {"exists": False}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    finally:
        con.close()
    return {"exists": True, "bytes": db.stat().st_size,
            "integrity": integrity, "tables": tables}


def cmd_rollback_drill(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if args.port in LIVE_PORTS:
        raise SystemExit(f"refusing live port {args.port}; pick an alternate")
    if not str(root).startswith("/tmp/"):
        raise SystemExit("refusing drill root outside /tmp (temp only, "
                         "never the live data dir)")
    repo = Path(args.repo).resolve()
    rust_bin = Path(args.rust_bin)
    if not rust_bin.is_absolute():
        rust_bin = repo / rust_bin
    python = Path(args.python)
    if not python.is_absolute():
        python = repo / python
    steps = [
        ("rust-1", [str(rust_bin)]),
        ("python", [str(python), "-m", "dashboard.api.main"]),
        ("rust-2", [str(rust_bin)]),
    ]
    plan = {
        "root": str(root), "port": args.port, "repo": str(repo),
        "data_dir": str(root / "dashboard"),
        "steps": [name for name, _ in steps],
        "commands": {name: cmd for name, cmd in steps},
        "env_keys": sorted(drill_env(root, args.port)),
    }
    if args.dry_run:
        print(json.dumps({"dry_run": True, **plan}, indent=2))
        print("dry-run: nothing started, nothing written")
        return 0
    for name, cmd in steps:
        if not Path(cmd[0]).exists():
            raise SystemExit(f"{name}: binary not found: {cmd[0]}")
    seed_root(root, args.port)
    env = {**os.environ, **drill_env(root, args.port)}
    # Strip anything that could point back at live state.
    for k in list(env):
        if k.startswith(("DASHBOARD_", "ATLAS_")) and k not in drill_env(root, args.port):
            del env[k]
    marker = root / "dashboard" / "rollback-marker.txt"
    results = []
    for name, cmd in steps:
        log = open(root / f"{name}.log", "wb")
        proc = subprocess.Popen(cmd, cwd=repo, env=env,
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            health = wait_health(args.port, proc)
            mem = proc_mem(proc.pid)
            if name == "rust-1":
                marker.write_text("written under rust-1\n")
            results.append({"step": name, "health": health, "mem": mem,
                            "marker_present": marker.exists(),
                            "db": db_state(root)})
            print(f"{name}: health={health} rss_kib={mem.get('rss_kib')} "
                  f"marker={marker.exists()} db={results[-1]['db'].get('integrity')}")
        finally:
            stop(proc)
            log.close()
        time.sleep(0.5)  # let the port release before the next tenant
    ok = (len(results) == 3
          and all(r["health"]["status"] == 200 for r in results)
          and all(r["marker_present"] for r in results)
          and all(r["db"].get("integrity") == "ok" for r in results))
    print(json.dumps({"ok": ok, **plan, "results": results}, indent=2))
    print("PASS rollback drill" if ok else "FAIL rollback drill")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("bench", help="read-only route bench")
    b.add_argument("--base-url", required=True)
    b.add_argument("--route", action="append",
                   help="repeatable; default health/auth-status/index")
    b.add_argument("--n", type=int, default=100)
    b.add_argument("--warmup", type=int, default=10)
    b.add_argument("--pid", type=int, help="pid for RSS/PSS before/after")
    b.add_argument("--concurrency", type=int, default=1)
    b.add_argument("--concurrency-n", type=int, default=30,
                   help="requests per concurrent client")
    b.add_argument("--cookie-env",
                   help="env var holding a Cookie header value (never printed)")
    b.add_argument("--timeout", type=float, default=10.0)
    b.add_argument("--i-know-this-is-live", action="store_true")
    b.add_argument("--json", action="store_true")
    b.set_defaults(fn=cmd_bench)

    d = sub.add_parser("rollback-drill", help="Rust->Python->Rust, temp only")
    d.add_argument("--root", default="/tmp/atlas-rollback-drill")
    d.add_argument("--port", type=int, default=18123)
    d.add_argument("--repo", default="/root/atlas")
    d.add_argument("--rust-bin", default="rust/target/release/atlas-dashboard")
    d.add_argument("--python", default=".venv/bin/python")
    d.add_argument("--dry-run", action="store_true")
    d.set_defaults(fn=cmd_rollback_drill)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
