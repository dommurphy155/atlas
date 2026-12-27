"""Benchmark honesty loop: measured tok/s beside the estimate.

Plan refs: §4.3 (post-install verification, measured beside estimate,
calibration), §5.2 (installed.json ``measured{}``), Phase 3 benchmark button.

Rules: never fabricate. A number is only reported when it came from
llama-server ``timings``, response ``usage`` + wall clock, streamed TTFT,
or a real ``llama-bench`` run. Failures are recorded as ``error`` with
tok/s fields null. Stdlib only, synchronous, argv-array subprocess (no shell).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

try:  # package import (normal) or flat path-load by dashboard/CLI
    from .probes import Transport, default_transport, normalize_base_url
except ImportError:  # pragma: no cover
    from probes import Transport, default_transport, normalize_base_url  # type: ignore

_DEFAULT_PROMPT = (
    "Write a Python function that returns the nth Fibonacci number "
    "iteratively, with a short docstring. Code only."
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_metrics(prompt_tokens: Optional[int], completion_tokens: Optional[int],
                    *, ttft_s: Optional[float] = None,
                    total_s: Optional[float] = None,
                    timings: Optional[dict] = None) -> dict:
    """Pure math: derive decode/prefill tok/s from whatever was measured.

    Preference order: llama-server ``timings`` (exact server-side split) >
    TTFT split (prefill = prompt/ttft, decode = completion/(total-ttft)) >
    usage+wall only (decode labelled approximate, includes prefill).
    Missing inputs -> null, never a guessed number.
    """
    out: dict[str, Any] = {"decode_tok_s": None, "prefill_tok_s": None,
                           "ttft_ms": round(ttft_s * 1000, 1) if ttft_s else None,
                           "total_ms": round(total_s * 1000, 1) if total_s else None,
                           "prompt_tokens": prompt_tokens,
                           "completion_tokens": completion_tokens,
                           "source": None, "approximate": False}
    if timings:
        dec = timings.get("predicted_per_second")
        pre = timings.get("prompt_per_second")
        if dec:
            out["decode_tok_s"] = round(float(dec), 2)
        if pre:
            out["prefill_tok_s"] = round(float(pre), 2)
        out["prompt_tokens"] = timings.get("prompt_n", prompt_tokens)
        out["completion_tokens"] = timings.get("predicted_n", completion_tokens)
        if timings.get("prompt_ms") is not None:
            out["ttft_ms"] = round(float(timings["prompt_ms"]), 1)
        if out["decode_tok_s"] is not None or out["prefill_tok_s"] is not None:
            out["source"] = "llama_server_timings"
            return out
    if ttft_s and total_s and total_s > ttft_s:
        if prompt_tokens:
            out["prefill_tok_s"] = round(prompt_tokens / ttft_s, 2)
        if completion_tokens:
            out["decode_tok_s"] = round(completion_tokens / (total_s - ttft_s), 2)
        if out["decode_tok_s"] is not None:
            out["source"] = "stream_ttft_split"
            return out
    if total_s and completion_tokens:
        # No split available: this understates decode (prefill included).
        out["decode_tok_s"] = round(completion_tokens / total_s, 2)
        out["source"] = "usage_wall_clock"
        out["approximate"] = True
    return out


def _stream_measure(url: str, headers: dict, body: dict, timeout: float,
                    opener_factory: Optional[Callable] = None) -> dict:
    """Real SSE streaming request; measures TTFT + total, usage if sent."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    req.add_header("Content-Type", "application/json")
    opener = (opener_factory or (lambda: urllib.request.build_opener(
        urllib.request.ProxyHandler({}))))()
    started = time.monotonic()
    ttft = None
    usage: dict = {}
    timings = None
    chunks = 0
    with opener.open(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            if isinstance(event.get("timings"), dict):
                timings = event["timings"]
            choices = event.get("choices") or []
            delta = (choices[0].get("delta") or {}) if choices else {}
            if delta.get("content") or delta.get("reasoning_content"):
                chunks += 1
                if ttft is None:
                    ttft = time.monotonic() - started
    total = time.monotonic() - started
    return compute_metrics(usage.get("prompt_tokens"),
                           usage.get("completion_tokens") or (chunks or None),
                           ttft_s=ttft, total_s=total, timings=timings)


def benchmark_endpoint(base_url: str, model: str, api_key: Optional[str] = None,
                       *, prompt: str = _DEFAULT_PROMPT, max_tokens: int = 128,
                       stream: bool = False, timeout: float = 300.0,
                       transport: Optional[Transport] = None,
                       conditions: Optional[dict] = None) -> dict:
    """Timed generation against a llama-server / OpenAI-compatible endpoint.

    Returns a measurement dict (``kind: "measured"``) or, on failure,
    ``{error: ..., decode_tok_s: None, ...}``. Never raises for endpoint
    failures and never invents a tok/s.
    """
    base = normalize_base_url(base_url)
    url = f"{base}/chat/completions"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {"model": model, "temperature": 0,
                            "max_tokens": max_tokens,
                            "messages": [{"role": "user", "content": prompt}]}
    result: dict[str, Any] = {
        "kind": "measured", "model": model, "base_url": base,
        "measured_at": _now_iso(), "error": None,
        "conditions": {"max_tokens": max_tokens, "stream": stream,
                       "prompt_chars": len(prompt), **(conditions or {})},
        "decode_tok_s": None, "prefill_tok_s": None, "ttft_ms": None,
        "total_ms": None, "prompt_tokens": None, "completion_tokens": None,
        "source": None, "approximate": False,
    }
    try:
        if stream and transport is None:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
            result.update(_stream_measure(url, headers, body, timeout))
            return result
        send = transport or default_transport
        started = time.monotonic()
        status, resp, _ = send("POST", url, headers, body, timeout)
        total = time.monotonic() - started
        if status != 200 or not isinstance(resp, dict):
            result["error"] = f"HTTP {status}: {str(resp)[:300]}"
            result["total_ms"] = round(total * 1000, 1)
            return result
        usage = resp.get("usage") or {}
        result.update(compute_metrics(
            usage.get("prompt_tokens"), usage.get("completion_tokens"),
            total_s=total, timings=resp.get("timings")))
        if result["decode_tok_s"] is None:
            result["error"] = "endpoint returned no usage/timings; tok/s not measurable"
        return result
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        return result


def _estimate_value(estimate: Any) -> Optional[float]:
    """Accept float | {value} | estimator output {est_decode_tok_s:{value}}."""
    if estimate is None:
        return None
    if isinstance(estimate, (int, float)):
        return float(estimate)
    if isinstance(estimate, dict):
        for key in ("est_decode_tok_s", "decode_tok_s", "value"):
            if key in estimate:
                return _estimate_value(estimate[key])
    return None


def compare_estimate(estimate: Any, measurement: dict,
                     conditions: Optional[dict] = None) -> Optional[dict]:
    """Calibration record {ratio, conditions,...}; None if not comparable."""
    est = _estimate_value(estimate)
    meas = measurement.get("decode_tok_s")
    if not est or not meas:
        return None
    ratio = meas / est
    return {"ratio": round(ratio, 3), "estimate_tok_s": round(est, 2),
            "measured_tok_s": meas,
            "delta_pct": round((ratio - 1) * 100, 1),
            "within_30pct": 0.7 <= ratio <= 1.3,
            "conditions": conditions or measurement.get("conditions") or {},
            "compared_at": _now_iso()}


def _installed_path(data_dir_or_path: str | Path) -> Path:
    p = Path(data_dir_or_path)
    return p if p.suffix == ".json" else p / "local_data" / "installed.json"


def record_measurement(data_dir_or_path: str | Path, measurement: dict,
                       *, preset_name: Optional[str] = None,
                       catalogue_id: Optional[str] = None,
                       quant: Optional[str] = None,
                       estimate: Any = None) -> dict:
    """Store ``measured{}`` beside the estimate in installed.json (§5.2).

    Finds the model entry by preset_name, else catalogue_id (+quant).
    Atomic write, all other registry fields preserved. Raises ValueError
    if no matching entry (caller bug / not installed) rather than creating
    a phantom registry entry. Returns the stored measured dict including
    ``calibration`` when an estimate was supplied and comparable.
    """
    path = _installed_path(data_dir_or_path)
    registry = json.loads(path.read_text()) if path.exists() else {}
    models = registry.get("models") or []
    entry = None
    for m in models:
        if preset_name and m.get("preset_name") == preset_name:
            entry = m
            break
        if catalogue_id and m.get("catalogue_id") == catalogue_id \
                and (quant is None or m.get("quant") == quant):
            entry = m
            break
    if entry is None:
        raise ValueError(
            f"no installed model matching preset={preset_name!r} "
            f"catalogue_id={catalogue_id!r} quant={quant!r} in {path}")
    measured = {k: measurement.get(k) for k in (
        "decode_tok_s", "prefill_tok_s", "ttft_ms", "total_ms",
        "prompt_tokens", "completion_tokens", "source", "approximate",
        "conditions", "measured_at", "error")}
    measured["kind"] = "measured"
    calibration = compare_estimate(estimate, measurement)
    if calibration:
        measured["calibration"] = calibration
    entry["measured"] = measured
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(registry, indent=2) + "\n")
    os.replace(tmp, path)
    return measured


def benchmark_and_record(data_dir_or_path: str | Path, base_url: str, model: str,
                         api_key: Optional[str] = None, *, estimate: Any = None,
                         preset_name: Optional[str] = None,
                         catalogue_id: Optional[str] = None,
                         quant: Optional[str] = None, **kw: Any) -> dict:
    """Benchmark + persist (failures persisted as error, tok/s null)."""
    measurement = benchmark_endpoint(base_url, model, api_key, **kw)
    measured = record_measurement(data_dir_or_path, measurement,
                                  preset_name=preset_name,
                                  catalogue_id=catalogue_id, quant=quant,
                                  estimate=estimate)
    return {**measurement, "measured": measured,
            "calibration": measured.get("calibration")}


# --------------------------------------------------------------------------
# llama-bench helper (only when the binary is actually present)
# --------------------------------------------------------------------------

def find_llama_bench(explicit: Optional[str] = None,
                     search_dirs: Optional[list] = None) -> Optional[str]:
    if explicit:
        return explicit if Path(explicit).is_file() else None
    for d in search_dirs or []:
        for name in ("llama-bench", "llama-bench.exe"):
            cand = Path(d) / name
            if cand.is_file():
                return str(cand)
    return shutil.which("llama-bench")


def build_llama_bench_argv(binary: str, model_path: str, *,
                           n_prompt: int = 512, n_gen: int = 128,
                           threads: Optional[int] = None,
                           gpu_layers: Optional[int] = None,
                           output_format: str = "json") -> list[str]:
    argv = [binary, "-m", str(model_path),
            "-p", str(n_prompt), "-n", str(n_gen)]
    if threads is not None:
        argv += ["-t", str(threads)]
    if gpu_layers is not None:
        argv += ["-ngl", str(gpu_layers)]
    if output_format:
        argv += ["-o", output_format]
    return argv


_TS_RE = re.compile(r"([\d.]+)\s*(?:±|\+/-)\s*([\d.]+)")
_TEST_RE = re.compile(r"\b(pp|tg)(\d+)\b")


def parse_llama_bench_output(text: str) -> dict:
    """Parse llama-bench JSON (``-o json``) or markdown table output.

    Returns ``{tests: {pp512: {tok_s, stddev}, tg128: {...}},
    prompt_tok_s, decode_tok_s}`` with nulls for anything not present.
    """
    tests: dict[str, dict] = {}
    stripped = (text or "").strip()
    rows: Any = None
    try:
        rows = json.loads(stripped)
    except ValueError:
        # JSON may follow log lines; try the outermost array.
        start, end = stripped.find("["), stripped.rfind("]")
        if start >= 0 and end > start:
            try:
                rows = json.loads(stripped[start:end + 1])
            except ValueError:
                rows = None
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            n_prompt, n_gen = row.get("n_prompt"), row.get("n_gen")
            avg = row.get("avg_ts")
            if avg is None:
                continue
            if n_prompt:
                tests[f"pp{n_prompt}"] = {"tok_s": round(float(avg), 2),
                                          "stddev": row.get("stddev_ts")}
            if n_gen:
                tests[f"tg{n_gen}"] = {"tok_s": round(float(avg), 2),
                                       "stddev": row.get("stddev_ts")}
    else:
        for line in stripped.splitlines():
            m_test, m_ts = _TEST_RE.search(line), _TS_RE.search(line)
            if m_test and m_ts:
                tests[f"{m_test.group(1)}{m_test.group(2)}"] = {
                    "tok_s": float(m_ts.group(1)), "stddev": float(m_ts.group(2))}
    prompt = next((v["tok_s"] for k, v in tests.items() if k.startswith("pp")), None)
    decode = next((v["tok_s"] for k, v in tests.items() if k.startswith("tg")), None)
    return {"tests": tests, "prompt_tok_s": prompt, "decode_tok_s": decode}


def run_llama_bench(model_path: str, *, binary: Optional[str] = None,
                    search_dirs: Optional[list] = None, timeout: float = 900.0,
                    runner: Callable = subprocess.run, **kw: Any) -> dict:
    """Run llama-bench if present. Absent binary -> error, no invented data."""
    found = find_llama_bench(binary, search_dirs)
    if not found:
        return {"available": False, "decode_tok_s": None, "prompt_tok_s": None,
                "error": "llama-bench binary not found", "tests": {}}
    argv = build_llama_bench_argv(found, model_path, **kw)
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return {"available": True, "decode_tok_s": None, "prompt_tok_s": None,
                "error": f"{type(e).__name__}: {e}", "tests": {}, "argv": argv}
    if proc.returncode != 0:
        return {"available": True, "decode_tok_s": None, "prompt_tok_s": None,
                "error": f"llama-bench exit {proc.returncode}: "
                         f"{(proc.stderr or proc.stdout or '')[-500:]}",
                "tests": {}, "argv": argv}
    parsed = parse_llama_bench_output(proc.stdout or "")
    return {"available": True, "error": None if parsed["tests"] else
            "llama-bench output contained no pp/tg results",
            "kind": "measured", "source": "llama_bench",
            "measured_at": _now_iso(), "argv": argv, **parsed}


__all__ = ["benchmark_endpoint", "benchmark_and_record", "record_measurement",
           "compare_estimate", "compute_metrics", "find_llama_bench",
           "build_llama_bench_argv", "parse_llama_bench_output",
           "run_llama_bench"]
