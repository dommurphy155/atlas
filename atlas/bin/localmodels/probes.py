"""Tool-calling probes + detect-and-connect for local inference servers.

Plan refs: atlas-local-discovery-plan.md §4.2 (detect existing runtimes),
§4.6 (tool-calling verification only upgraded after probe suite passes),
Phase 3 (tool-call probe suite, detect-and-connect prompts).

Stdlib only, synchronous (callers: CLI directly, dashboard via threadpool).
No config is ever written here: detect-and-connect only *suggests* a custom
source for the existing LOCAL provider; the caller/user decides to save it.

Transport protocol (injectable for tests; default is urllib with proxies
disabled so a loopback server is never reached via HTTP_PROXY):

    transport(method, url, headers, json_body, timeout)
        -> (status:int, body:dict|bytes|str|None, headers:dict)

Verification honesty: ``verification_level`` is upgraded to
``"probe_verified"`` only when every check passes. On any failure the
caller's ``current_verification`` is returned unchanged (never downgraded
here, never upgraded on a partial pass).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

Transport = Callable[[str, str, dict, Optional[dict], float], tuple]

VERIFIED_LEVEL = "probe_verified"
_TOOL_NAME = "get_weather"
_TOOL_CITY = "Paris"
_TOOL_RESULT = {"city": _TOOL_CITY, "temperature_c": 21, "condition": "clear"}

_OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": _TOOL_NAME,
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "units": {"type": "string", "enum": ["celsius", "fahrenheit"]},
            },
            "required": ["city"],
            "additionalProperties": False,
        },
    },
}
_ANTHROPIC_TOOL = {
    "name": _TOOL_NAME,
    "description": "Get the current weather for a city.",
    "input_schema": _OPENAI_TOOL["function"]["parameters"],
}
_PROMPT = (
    f"Use the {_TOOL_NAME} tool to check the weather in {_TOOL_CITY} "
    "in celsius. You must call the tool, do not answer from memory."
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_base_url(url: str) -> str:
    """``host:port`` / ``http://host:port`` / ``.../v1/`` -> ``.../v1``."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u
    if not u.endswith("/v1"):
        u += "/v1"
    return u


def _root_url(base_url: str) -> str:
    u = normalize_base_url(base_url)
    return u[:-3] if u.endswith("/v1") else u


def default_transport(method: str, url: str, headers: dict,
                      json_body: Optional[dict], timeout: float) -> tuple:
    data = json.dumps(json_body).encode() if json_body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # ProxyHandler({}) : never route loopback inference via HTTP_PROXY.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, _maybe_json(raw), dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, _maybe_json(e.read()), dict(e.headers.items()) if e.headers else {}


def _maybe_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return raw


def _headers(api_key: Optional[str], shape: str) -> dict:
    h = {"Accept": "application/json"}
    if shape == "anthropic":
        h["anthropic-version"] = "2023-06-01"
        if api_key:
            h["x-api-key"] = api_key
            h["Authorization"] = f"Bearer {api_key}"
    elif api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


def _check(name: str, passed: bool, detail: str, started: float) -> dict:
    return {"name": name, "passed": bool(passed), "detail": detail,
            "latency_ms": round((time.monotonic() - started) * 1000, 1)}


def _validate_args(args: Any) -> tuple[bool, str]:
    """args may be a JSON string (OpenAI) or dict (Anthropic tool_use)."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return False, "tool arguments are not valid JSON"
    if not isinstance(args, dict):
        return False, f"tool arguments are {type(args).__name__}, not an object"
    city = args.get("city")
    if not isinstance(city, str) or not city.strip():
        return False, "required string argument 'city' missing/empty"
    if "units" in args and args["units"] not in ("celsius", "fahrenheit"):
        return False, f"'units'={args['units']!r} not in enum [celsius, fahrenheit]"
    extra = set(args) - {"city", "units"}
    if extra:
        return False, f"unexpected arguments {sorted(extra)} (additionalProperties=false)"
    return True, f"arguments valid: city={city!r}"


def _openai_tool_call(body: Any) -> tuple[Optional[dict], str]:
    try:
        msg = body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return None, "response has no choices[0].message"
    calls = msg.get("tool_calls") or []
    if not calls:
        # Some servers emit legacy function_call; that is not the structured
        # shape Atlas/harnesses consume, so it does not count as a pass.
        return None, "no structured tool_calls in response (text/legacy only)"
    fn = (calls[0] or {}).get("function") or {}
    if fn.get("name") != _TOOL_NAME:
        return None, f"tool call name {fn.get('name')!r} != {_TOOL_NAME!r}"
    return {"id": calls[0].get("id") or "call_probe", "message": msg,
            "arguments": fn.get("arguments")}, "structured tool call emitted"


def _anthropic_tool_use(body: Any) -> tuple[Optional[dict], str]:
    if not isinstance(body, dict) or not isinstance(body.get("content"), list):
        return None, "response has no Anthropic content blocks"
    for block in body["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            if block.get("name") != _TOOL_NAME:
                return None, f"tool_use name {block.get('name')!r} != {_TOOL_NAME!r}"
            return {"id": block.get("id") or "toolu_probe",
                    "content": body["content"],
                    "arguments": block.get("input")}, "tool_use block emitted"
    return None, "no tool_use block in Anthropic response"


def _text_of(body: Any, shape: str) -> str:
    if shape == "anthropic":
        if isinstance(body, dict):
            return "".join(b.get("text", "") for b in body.get("content") or []
                           if isinstance(b, dict) and b.get("type") == "text")
        return ""
    try:
        return body["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def run_tool_call_probe(base_url: str, model: str, api_key: Optional[str] = None,
                        *, shape: str = "openai",
                        current_verification: str = "unverified",
                        timeout: float = 120.0,
                        transport: Optional[Transport] = None) -> dict:
    """Probe tool-calling against an OpenAI-compatible (or Anthropic-shaped)
    endpoint. ``shape="anthropic"`` targets the Atlas proxy translation path
    (``POST {base}/v1/messages`` -> tool_use blocks); ``base_url`` is then the
    proxy root or its ``/v1`` URL.

    Returns ``{passed, checks[], latency_ms, verification_level, ...}``.
    Never raises for endpoint failures: they become failed checks.
    """
    if shape not in ("openai", "anthropic"):
        raise ValueError(f"shape must be 'openai' or 'anthropic', got {shape!r}")
    send = transport or default_transport
    root = _root_url(base_url)
    url = f"{root}/v1/messages" if shape == "anthropic" else f"{root}/v1/chat/completions"
    headers = _headers(api_key, shape)
    checks: list[dict] = []
    started_all = time.monotonic()
    error: Optional[str] = None

    def post(body: dict) -> tuple[int, Any]:
        status, resp, _ = send("POST", url, headers, body, timeout)
        return status, resp

    def finish() -> dict:
        passed = len(checks) == 4 and all(c["passed"] for c in checks)
        return {
            "passed": passed,
            "checks": checks,
            "latency_ms": round((time.monotonic() - started_all) * 1000, 1),
            # Only upgrade on a full pass; otherwise echo caller's level.
            "verification_level": VERIFIED_LEVEL if passed else current_verification,
            "verification_upgraded": bool(passed and current_verification != VERIFIED_LEVEL),
            "shape": shape, "model": model, "base_url": normalize_base_url(base_url),
            "checked_at": _now_iso(), "error": error,
        }

    # 1+2: structured call + argument schema.
    t = time.monotonic()
    if shape == "anthropic":
        body1: dict = {"model": model, "max_tokens": 512, "temperature": 0,
                       "messages": [{"role": "user", "content": _PROMPT}],
                       "tools": [_ANTHROPIC_TOOL]}
    else:
        body1 = {"model": model, "temperature": 0, "max_tokens": 512,
                 "messages": [{"role": "user", "content": _PROMPT}],
                 "tools": [_OPENAI_TOOL], "tool_choice": "auto"}
    try:
        status, resp = post(body1)
    except Exception as e:  # connection refused, timeout, DNS...
        error = f"{type(e).__name__}: {e}"
        checks.append(_check("structured_tool_call", False, error, t))
        return finish()
    if status != 200:
        error = f"HTTP {status}: {str(resp)[:300]}"
        checks.append(_check("structured_tool_call", False, error, t))
        return finish()
    call, detail = (_anthropic_tool_use(resp) if shape == "anthropic"
                    else _openai_tool_call(resp))
    checks.append(_check("structured_tool_call", call is not None, detail, t))
    if call is None:
        return finish()

    t = time.monotonic()
    ok, detail = _validate_args(call["arguments"])
    checks.append(_check("args_valid_json_schema", ok, detail, t))
    if not ok:
        return finish()

    # 3: tool-result round-trip.
    result_text = json.dumps(_TOOL_RESULT)
    follow = "What is the temperature in the tool result? Answer with the number."
    if shape == "anthropic":
        msgs: list = [
            {"role": "user", "content": _PROMPT},
            {"role": "assistant", "content": call["content"]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call["id"],
                 "content": result_text},
                {"type": "text", "text": follow}]},
        ]
        body2 = {"model": model, "max_tokens": 256, "temperature": 0,
                 "messages": msgs, "tools": [_ANTHROPIC_TOOL]}
    else:
        msgs = [
            {"role": "user", "content": _PROMPT},
            call["message"],
            {"role": "tool", "tool_call_id": call["id"], "content": result_text},
            {"role": "user", "content": follow},
        ]
        body2 = {"model": model, "temperature": 0, "max_tokens": 256,
                 "messages": msgs, "tools": [_OPENAI_TOOL]}
    t = time.monotonic()
    try:
        status, resp2 = post(body2)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        checks.append(_check("tool_result_round_trip", False, error, t))
        return finish()
    text2 = _text_of(resp2, shape) if status == 200 else ""
    ok = status == 200 and "21" in text2
    checks.append(_check("tool_result_round_trip", ok,
                         f"HTTP {status}, reply={text2[:200]!r}", t))
    if not ok:
        return finish()

    # 4: multi-turn memory (same conversation, no tool needed).
    ask = "Which city did you just check the weather for? One word."
    if shape == "anthropic":
        msgs3 = msgs + [{"role": "assistant",
                         "content": [{"type": "text", "text": text2}]},
                        {"role": "user", "content": ask}]
        body3 = {"model": model, "max_tokens": 128, "temperature": 0,
                 "messages": msgs3, "tools": [_ANTHROPIC_TOOL]}
    else:
        msgs3 = msgs + [{"role": "assistant", "content": text2},
                        {"role": "user", "content": ask}]
        body3 = {"model": model, "temperature": 0, "max_tokens": 128,
                 "messages": msgs3, "tools": [_OPENAI_TOOL]}
    t = time.monotonic()
    try:
        status, resp3 = post(body3)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        checks.append(_check("multi_turn", False, error, t))
        return finish()
    text3 = _text_of(resp3, shape) if status == 200 else ""
    checks.append(_check("multi_turn",
                         status == 200 and _TOOL_CITY.lower() in text3.lower(),
                         f"HTTP {status}, reply={text3[:200]!r}", t))
    return finish()


def probe_via_atlas_proxy(proxy_base_url: str, model: str,
                          api_key: Optional[str] = None, **kw: Any) -> dict:
    """Probe through Atlas proxy translation (Anthropic messages/tool_use)."""
    return run_tool_call_probe(proxy_base_url, model, api_key,
                               shape="anthropic", **kw)


# --------------------------------------------------------------------------
# Detect-and-connect (Ollama / LM Studio / llama-server already running)
# --------------------------------------------------------------------------

# (port, likely kind). 8080/9931 llama-server (default port moved 8080->9931),
# 8000 commonly vLLM/other OpenAI servers -> kind resolved by probing.
_CANDIDATES = [(11434, "ollama"), (1234, "lm_studio"),
               (8080, "llama_server"), (9931, "llama_server"),
               (8000, "openai_compatible")]

_OLLAMA_WARNING = (
    "Ollama context is not per-request: default tier is ~4K unless set via "
    "Modelfile num_ctx / OLLAMA_CONTEXT_LENGTH. Agent harnesses need >=32K; "
    "raise it before using this as an agent model."
)


def _get(send: Transport, url: str, timeout: float) -> tuple[int, Any]:
    try:
        status, body, _ = send("GET", url, {"Accept": "application/json"}, None, timeout)
        return status, body
    except Exception:
        return 0, None


def _model_ids(body: Any) -> list[str]:
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return []
    ids = []
    for entry in body["data"]:
        if isinstance(entry, dict) and entry.get("id") and entry["id"] != "default":
            ids.append(str(entry["id"]))  # filter phantom router 'default'
    return ids


def _identify(send: Transport, root: str, hint: str, models_body: Any,
              timeout: float) -> tuple[str, Optional[str]]:
    """Resolve kind via version/props endpoints + /v1/models shape."""
    status, body = _get(send, f"{root}/api/version", timeout)
    if status == 200 and isinstance(body, dict) and "version" in body:
        return "ollama", str(body["version"])
    status, body = _get(send, f"{root}/api/v0/models", timeout)
    if status == 200 and isinstance(body, dict) and isinstance(body.get("data"), list):
        return "lm_studio", None
    status, body = _get(send, f"{root}/props", timeout)
    if status == 200 and isinstance(body, dict) and (
            "default_generation_settings" in body or "total_slots" in body
            or "model_path" in body):
        return "llama_server", str(body.get("build_info") or "") or None
    owners = {str(e.get("owned_by", "")).lower()
              for e in (models_body.get("data") or []) if isinstance(e, dict)} \
        if isinstance(models_body, dict) else set()
    if any("ollama" in o for o in owners):
        return "ollama", None
    if any("lmstudio" in o or "lm studio" in o for o in owners):
        return "lm_studio", None
    if any("llama" in o for o in owners):
        return "llama_server", None
    return hint, None


def detect_existing_runtimes(host: str = "127.0.0.1",
                             candidates: Optional[list] = None,
                             *, timeout: float = 0.6,
                             transport: Optional[Transport] = None) -> list[dict]:
    """Probe common local runtime ports. Pure read: writes no config.

    Returns one entry per reachable OpenAI-compatible server:
    ``{kind, base_url, models[], version, warnings[],
       connect_suggestion: {source: "custom", base_url, model, models}}``
    ready to drop into the existing LOCAL custom source if the user accepts.
    """
    send = transport or default_transport
    found: list[dict] = []
    for port, hint in (candidates if candidates is not None else _CANDIDATES):
        root = f"http://{host}:{port}"
        status, body = _get(send, f"{root}/v1/models", timeout)
        if status != 200:
            continue
        models = _model_ids(body)
        if not models and not (isinstance(body, dict) and isinstance(body.get("data"), list)):
            continue  # something answered, but it is not an OpenAI server
        kind, version = _identify(send, root, hint, body, timeout)
        warnings = [_OLLAMA_WARNING] if kind == "ollama" else []
        if not models:
            warnings.append("server reachable but lists no models yet")
        base_url = f"{root}/v1"
        found.append({
            "kind": kind, "base_url": base_url, "url": root,
            "models": models, "version": version, "reachable": True,
            "warnings": warnings,
            "connect_suggestion": {
                "source": "custom", "base_url": base_url,
                "model": models[0] if models else None, "models": models,
            },
        })
    return found


__all__ = ["run_tool_call_probe", "probe_via_atlas_proxy",
           "detect_existing_runtimes", "normalize_base_url",
           "default_transport", "VERIFIED_LEVEL"]
