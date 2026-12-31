"""Golden contract harness: run CASES against a proxy + mock upstream.

Examples (from repo root):
  python -m tests.rust_proxy_parity.harness --spawn-python \
      --capture tests/rust_proxy_parity/golden/python-df7b456.json
  python -m tests.rust_proxy_parity.harness \
      --rust-bin rust/bin/atlas-proxy \
      --compare tests/rust_proxy_parity/golden/python-df7b456.json
  python -m tests.rust_proxy_parity.harness --base-url http://127.0.0.1:8788 \
      --mock-url http://127.0.0.1:18901 --only 'chat_.*'

Normalization removes only volatile values (timestamps, generated ids,
key-pool counters that depend on case order). Status, error shape, SSE
event sequence, upstream path/auth/translated body are pinned exactly.
Exit 0 = all expect-statuses met and (if comparing) golden matches.
"""
from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

if __package__ in (None, ""):  # direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.rust_proxy_parity import cases as cases_mod
    from tests.rust_proxy_parity import common, mock_upstream
else:
    from . import cases as cases_mod
    from . import common, mock_upstream

VOLATILE_KEYS = {"created", "created_at", "listen", "cooldown_remaining_s",
                 "last_latency_ms", "total_requests", "total_errors",
                 "in_flight", "sticky_uses", "healthy", "cooling",
                 "suspended", "healthy_keys", "cooling_keys",
                 "suspended_keys", "keys_loaded"}
# health_keys detail is order/state dependent; pin shape, not counters.
SHAPE_ONLY_PATHS = {"/health", "/health/keys", "/stats", "/"}


def normalize(obj, path=""):
    if isinstance(obj, dict):
        out = {}
        for k in sorted(obj):
            if k in ("created", "created_at"):
                out[k] = "<timestamp>"
            elif k in VOLATILE_KEYS and path in SHAPE_ONLY_PATHS:
                out[k] = "<volatile>"
            elif k == "keys" and path == "/health/keys":
                out[k] = [normalize(x, path) for x in obj[k][:1]] + \
                    [f"<{len(obj[k])} keys>"]
            else:
                out[k] = normalize(obj[k], path)
        return out
    if isinstance(obj, list):
        return [normalize(x, path) for x in obj]
    if isinstance(obj, str):
        obj = re.sub(r"\b(resp|msg|call)_parity-[a-z0-9_-]+", r"\1_<rid>", obj)
        obj = re.sub(r"parity-[a-z0-9_-]+", "<rid>", obj)
        return obj
    return obj


def parse_sse(raw: bytes):
    events = []
    for frame in re.split(rb"\r?\n\r?\n", raw):
        if not frame.strip():
            continue
        if frame.strip().startswith(b":"):
            events.append({"event": "<keepalive>", "data": None})
            continue
        name, data = None, None
        for line in frame.splitlines():
            if line.startswith(b"event:"):
                name = line[6:].strip().decode()
            elif line.startswith(b"data:"):
                data = line[5:].strip().decode("utf-8", "replace")
        if data == "[DONE]":
            events.append({"event": name or "data", "data": "[DONE]"})
        elif data is not None:
            try:
                events.append({"event": name or "data",
                               "data": json.loads(data)})
            except ValueError:
                events.append({"event": name or "data", "data": data})
    return events


def run_case(base: str, mock: str, case: dict, timeout: float) -> dict:
    # Reset mock state (counts + request log) between cases.
    _request(mock, "POST", "/__mock/reset", b"{}", {})
    body = case.get("raw")
    headers = {"x-request-id": f"parity-{case['name']}"}
    headers.update(case.get("headers") or {})
    if body is None and case.get("json") is not None:
        body = json.dumps(case["json"]).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _request(
        base, case["method"], case["path"], body, headers, timeout)
    ctype = resp_headers.get("content-type", "")
    if "text/event-stream" in ctype:
        payload = {"sse": parse_sse(raw)}
    elif raw:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"_text": raw.decode("utf-8", "replace")}
    else:
        payload = None
    upstream = json.loads(_request(mock, "GET", "/__mock/requests",
                                   None, {})[2])["requests"]
    # Prewarm /models polls are not part of the case contract.
    upstream = [u for u in upstream if not u["path"].endswith("/models")]
    result = {
        "name": case["name"],
        "status": status,
        "headers": {k: resp_headers[k] for k in sorted(resp_headers)
                    if k in ("content-type", "x-request-id",
                             "x-atlas-provider", "x-atlas-model",
                             "access-control-allow-origin",
                             "access-control-allow-methods",
                             "www-authenticate", "retry-after",
                             "cache-control", "x-accel-buffering")},
        "body": normalize(payload, case["path"]),
        "upstream": normalize(upstream),
    }
    # content-type charset spelling is not contract; media type is.
    if "content-type" in result["headers"]:
        result["headers"]["content-type"] = \
            result["headers"]["content-type"].split(";")[0].strip()
    return result


def _request(base, method, path, body, headers, timeout=30.0):
    u = urlparse(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def diff(a, b, path=""):
    """Yield human-readable differences between golden a and actual b."""
    if type(a) is not type(b):
        yield f"{path}: golden {a!r} != actual {b!r}"
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                yield f"{path}.{k}: only in actual {b[k]!r}"
            elif k not in b:
                yield f"{path}.{k}: only in golden {a[k]!r}"
            else:
                yield from diff(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        if len(a) != len(b):
            yield f"{path}: golden len {len(a)} != actual len {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            yield from diff(x, y, f"{path}[{i}]")
    elif a != b:
        yield f"{path}: golden {a!r} != actual {b!r}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", help="already-running proxy")
    ap.add_argument("--mock-url", help="already-running mock upstream")
    ap.add_argument("--spawn-python", action="store_true")
    ap.add_argument("--rust-bin")
    ap.add_argument("--rust-cmd", help="template with {port} {data_dir}")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--capture", help="write golden JSON here")
    ap.add_argument("--compare", help="compare against golden JSON")
    ap.add_argument("--out", help="write full results JSON here")
    ap.add_argument("--only", help="regex on case name")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--extra-env", action="append", default=[],
                    metavar="K=V", help="extra env for spawned target")
    ap.add_argument("--runtime-provider", default="openrouter",
                    help="runtime_provider.json provider for spawned "
                         "target (second-instance cases: dahl, kilo, "
                         "local, nvidia)")
    ap.add_argument("--runtime-model", default="mock-model")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()

    mock_server = None
    spawned = None
    if args.mock_url:
        mock = args.mock_url
        mock_port = urlparse(mock).port
    else:
        mock_server = mock_upstream.serve(0)
        mock_port = mock_server.server_address[1]
        mock = f"http://127.0.0.1:{mock_port}"
    try:
        extra_env = dict(kv.split("=", 1) for kv in args.extra_env)
        if args.spawn_python:
            port = common.free_port()
            spawned = common.spawn_python(
                repo, mock_port, port, extra_env=extra_env,
                runtime_provider=args.runtime_provider,
                runtime_model=args.runtime_model)
            base = f"http://127.0.0.1:{port}"
        elif args.rust_bin or args.rust_cmd:
            port = common.free_port()
            spawned = common.spawn_rust(
                repo, mock_port, port, rust_bin=args.rust_bin,
                rust_cmd=args.rust_cmd, extra_env=extra_env,
                runtime_provider=args.runtime_provider,
                runtime_model=args.runtime_model)
            base = f"http://127.0.0.1:{port}"
        elif args.base_url:
            base = args.base_url
        else:
            ap.error("one of --spawn-python/--rust-bin/--rust-cmd/"
                     "--base-url is required")
        selected = [c for c in cases_mod.CASES
                    if not args.only or re.search(args.only, c["name"])]
        results, failures = [], []
        for case in selected:
            try:
                result = run_case(base, mock, case, args.timeout)
            except Exception as exc:  # harness must report, not crash
                result = {"name": case["name"], "status": None,
                          "error": f"{type(exc).__name__}: {exc}"}
            results.append(result)
            ok = result.get("status") == case["expect"]
            print(f"{'ok  ' if ok else 'FAIL'} {case['name']}: "
                  f"status={result.get('status')} expect={case['expect']} "
                  f"upstream={len(result.get('upstream') or [])}")
            if not ok:
                failures.append(case["name"])
        payload = {"cases": results}
        if args.out:
            Path(args.out).write_text(json.dumps(payload, indent=2) + "\n")
        if args.capture:
            Path(args.capture).write_text(
                json.dumps(payload, indent=2) + "\n")
            print(f"captured {len(results)} cases -> {args.capture}")
        if args.compare:
            golden = json.loads(Path(args.compare).read_text())
            golden_by = {c["name"]: c for c in golden["cases"]}
            for result in results:
                g = golden_by.get(result["name"])
                if g is None:
                    print(f"DIFF {result['name']}: not in golden")
                    failures.append(result["name"])
                    continue
                for line in diff(g, result, result["name"]):
                    print(f"DIFF {line}")
                    failures.append(result["name"])
        print(f"{len(results) - len(set(failures))}/{len(results)} cases ok")
        return 1 if failures else 0
    finally:
        if spawned:
            spawned.stop()
        if mock_server:
            mock_server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
