"""Benchmark honesty + catalogue update against mock servers (Builder E)."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from localmodels import benchmark, catalogue_update


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# --- benchmark math --------------------------------------------------------

def test_compute_metrics_prefers_llama_timings():
    m = benchmark.compute_metrics(100, 50, total_s=10.0, timings={
        "prompt_n": 512, "predicted_n": 128, "prompt_ms": 250.0,
        "predicted_ms": 2000.0, "prompt_per_second": 2048.0,
        "predicted_per_second": 64.0})
    assert m["decode_tok_s"] == 64.0 and m["prefill_tok_s"] == 2048.0
    assert m["ttft_ms"] == 250.0 and m["source"] == "llama_server_timings"
    assert m["approximate"] is False


def test_compute_metrics_ttft_split_and_wall_clock_fallback():
    m = benchmark.compute_metrics(1000, 100, ttft_s=0.5, total_s=2.5)
    assert m["prefill_tok_s"] == 2000.0 and m["decode_tok_s"] == 50.0
    assert m["source"] == "stream_ttft_split"
    m = benchmark.compute_metrics(1000, 100, total_s=2.0)
    assert m["decode_tok_s"] == 50.0 and m["prefill_tok_s"] is None
    assert m["approximate"] is True and m["source"] == "usage_wall_clock"
    m = benchmark.compute_metrics(None, None)
    assert m["decode_tok_s"] is None and m["source"] is None  # never fabricated


class _GenHandler(BaseHTTPRequestHandler):
    mode = "timings"  # timings | error

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.mode == "error":
            body, status = {"error": "model not loaded"}, 503
        else:
            body, status = {
                "choices": [{"message": {"content": "def fib(n): ..."}}],
                "usage": {"prompt_tokens": 512, "completion_tokens": 128},
                "timings": {"prompt_n": 512, "predicted_n": 128,
                            "prompt_ms": 100.0, "predicted_ms": 1600.0,
                            "prompt_per_second": 5120.0,
                            "predicted_per_second": 80.0}}, 200
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _installed(tmp_path):
    data = tmp_path / "data"
    path = data / "local_data" / "installed.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "runtime": {"port": 9},
                                "models": [{"catalogue_id": "qwen-x",
                                            "quant": "Q4_K_M",
                                            "preset_name": "qwen-x-q4",
                                            "measured": {"decode_tok_s": None}}],
                                "jobs": []}))
    return data, path


def test_benchmark_and_record_stores_measured_and_calibration(tmp_path):
    data, path = _installed(tmp_path)
    srv, url = _serve(_GenHandler)
    try:
        out = benchmark.benchmark_and_record(
            data, url, "qwen-x-q4", preset_name="qwen-x-q4",
            estimate={"est_decode_tok_s": {"value": 100, "kind": "estimated"}},
            conditions={"context": 32768})
    finally:
        srv.shutdown()
    assert out["decode_tok_s"] == 80.0 and out["error"] is None
    assert out["calibration"]["ratio"] == 0.8
    assert out["calibration"]["within_30pct"] is True
    registry = json.loads(path.read_text())
    measured = registry["models"][0]["measured"]
    assert measured["decode_tok_s"] == 80.0
    assert measured["prefill_tok_s"] == 5120.0
    assert measured["calibration"]["conditions"]["context"] == 32768
    assert registry["runtime"] == {"port": 9}  # other fields preserved


def test_benchmark_failure_recorded_as_error_not_fabricated(tmp_path):
    data, path = _installed(tmp_path)
    cls = type("H", (_GenHandler,), {"mode": "error"})
    srv, url = _serve(cls)
    try:
        out = benchmark.benchmark_and_record(data, url, "qwen-x-q4",
                                             catalogue_id="qwen-x",
                                             quant="Q4_K_M", estimate=100)
    finally:
        srv.shutdown()
    assert out["decode_tok_s"] is None and "503" in out["error"]
    assert out["calibration"] is None
    measured = json.loads(path.read_text())["models"][0]["measured"]
    assert measured["decode_tok_s"] is None and measured["error"]


def test_record_measurement_unknown_model_raises(tmp_path):
    data, _ = _installed(tmp_path)
    try:
        benchmark.record_measurement(data, {"decode_tok_s": 1.0},
                                     preset_name="nope")
        raise AssertionError("should have raised")
    except ValueError:
        pass


def test_llama_bench_parse_json_and_markdown_and_absent_binary():
    parsed = benchmark.parse_llama_bench_output(json.dumps([
        {"n_prompt": 512, "n_gen": 0, "avg_ts": 3000.5, "stddev_ts": 10.0},
        {"n_prompt": 0, "n_gen": 128, "avg_ts": 75.25, "stddev_ts": 1.5}]))
    assert parsed["prompt_tok_s"] == 3000.5 and parsed["decode_tok_s"] == 75.25
    parsed = benchmark.parse_llama_bench_output(
        "| qwen | 4 GiB | 7 B | CUDA | 8 | pp512 | 3000.50 ± 10.00 |\n"
        "| qwen | 4 GiB | 7 B | CUDA | 8 | tg128 | 75.25 ± 1.50 |\n")
    assert parsed["tests"]["pp512"]["tok_s"] == 3000.50
    assert parsed["decode_tok_s"] == 75.25
    argv = benchmark.build_llama_bench_argv("/x/llama-bench", "/m.gguf",
                                            gpu_layers=99)
    assert argv[:2] == ["/x/llama-bench", "-m"] and "-ngl" in argv
    absent = benchmark.run_llama_bench("/m.gguf", binary="/nonexistent/llama-bench")
    assert absent["available"] is False and absent["decode_tok_s"] is None


# --- catalogue update -------------------------------------------------------

def _catalogue(version="2026.12.26", generated=None, schema=1):
    # Remote catalogues must pass FULL shipped-schema validation (audit
    # fix), so the fixture embeds one real shipped entry.
    import json as _json
    shipped = _json.loads(
        (Path(__file__).resolve().parents[1] / "atlas" / "bin"
         / "localmodels" / "catalogue.json").read_text())
    entry = shipped["entries"][0]
    generated = generated or datetime.now(timezone.utc)
    return {"schema_version": schema, "catalogue_version": version,
            "generated_at": generated.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entries": [entry], "models": [entry]}


class _CatalogueHandler(BaseHTTPRequestHandler):
    catalogue = None
    checksum_ok = True
    etag = '"v2"'
    seen_headers = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).seen_headers.append(dict(self.headers))
        if self.path.endswith(".sha256"):
            raw_cat = json.dumps(self.catalogue).encode()
            digest = hashlib.sha256(raw_cat).hexdigest()
            if not self.checksum_ok:
                digest = "0" * 64
            raw = f"{digest}  catalogue.json\n".encode()
            status, ctype = 200, "text/plain"
        elif self.headers.get("If-None-Match") == self.etag:
            raw, status, ctype = b"", 304, "application/json"
        else:
            raw = json.dumps(self.catalogue).encode()
            status, ctype = 200, "application/json"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("ETag", self.etag)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _shipped(tmp_path, catalogue=None):
    p = tmp_path / "shipped.json"
    p.write_text(json.dumps(catalogue or _catalogue("2026.01.01")))
    return p


def test_catalogue_update_success_cache_and_no_hardware_data(tmp_path):
    cls = type("H", (_CatalogueHandler,),
               {"catalogue": _catalogue(), "seen_headers": []})
    srv, url = _serve(cls)
    try:
        out = catalogue_update.fetch_catalogue_update(
            f"{url}/catalogue.json", tmp_path / "data",
            shipped_path=_shipped(tmp_path))
        assert out["status"] == "updated" and out["source"] == "remote"
        assert out["catalogue_version"] == "2026.12.26" and out["stale"] is False
        # Second call inside TTL: served from cache, no new request.
        n = len(cls.seen_headers)
        out2 = catalogue_update.fetch_catalogue_update(
            f"{url}/catalogue.json", tmp_path / "data",
            shipped_path=_shipped(tmp_path))
        assert out2["status"] == "cache_fresh" and len(cls.seen_headers) == n
        # Forced refresh sends ETag, gets 304.
        out3 = catalogue_update.fetch_catalogue_update(
            f"{url}/catalogue.json", tmp_path / "data",
            shipped_path=_shipped(tmp_path), force=True)
        assert out3["status"] == "not_modified" and out3["source"] == "cache"
    finally:
        srv.shutdown()
    for headers in cls.seen_headers:  # pull-only: nothing about the host
        lowered = {k.lower() for k in headers}
        assert not (lowered & {"x-hardware", "x-gpu", "x-hostname"})
        assert "authorization" not in lowered


def test_catalogue_checksum_mismatch_fails_closed_to_shipped(tmp_path):
    cls = type("H", (_CatalogueHandler,),
               {"catalogue": _catalogue(), "checksum_ok": False,
                "seen_headers": []})
    srv, url = _serve(cls)
    try:
        out = catalogue_update.fetch_catalogue_update(
            f"{url}/catalogue.json", tmp_path / "data",
            shipped_path=_shipped(tmp_path))
    finally:
        srv.shutdown()
    assert out["status"] == "rejected_checksum"
    assert out["source"] == "shipped"
    assert out["catalogue_version"] == "2026.01.01"
    assert not (tmp_path / "data/local_data/catalogue_cache.json").exists()


def test_catalogue_network_error_fails_open_to_shipped(tmp_path):
    out = catalogue_update.fetch_catalogue_update(
        "https://127.0.0.1:1/catalogue.json", tmp_path / "data",
        shipped_path=_shipped(tmp_path), timeout=2)
    assert out["status"] == "network_error" and out["source"] == "shipped"
    assert out["catalogue"]["models"][0]["id"]


def test_catalogue_schema_and_staleness_and_https_rules(tmp_path):
    bad = _catalogue(schema=99)
    cls = type("H", (_CatalogueHandler,), {"catalogue": bad, "seen_headers": []})
    srv, url = _serve(cls)
    try:
        out = catalogue_update.fetch_catalogue_update(
            f"{url}/catalogue.json", tmp_path / "data",
            shipped_path=_shipped(tmp_path))
    finally:
        srv.shutdown()
    assert out["status"] == "rejected_schema" and out["source"] == "shipped"
    # Plain HTTP to a non-loopback host is refused before any fetch.
    out = catalogue_update.fetch_catalogue_update(
        "http://example.com/catalogue.json", tmp_path / "data",
        shipped_path=_shipped(tmp_path))
    assert out["source"] == "shipped" and "HTTPS" in out["error"]
    old = _catalogue(generated=datetime.now(timezone.utc) - timedelta(days=120))
    stale = catalogue_update.staleness(old)
    assert stale["stale"] is True and stale["age_days"] >= 120
    assert catalogue_update.catalogue_age_warning(old)
    # Signature stub: absent ok, present-but-unverifiable fails closed.
    assert catalogue_update.verify_signature(b"x", None) is True
    assert catalogue_update.verify_signature(b"x", b"sig") is False
