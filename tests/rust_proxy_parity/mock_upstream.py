"""Deterministic mock upstream for Rust/Python proxy parity.

Stdlib only. Serves OpenAI chat/completions, Anthropic messages and models
shapes under any provider prefix, e.g. /or/v1/chat/completions,
/nv/v1/chat/completions, /anthropic/v1/messages. The prefix in the recorded
request log is how the harness proves which provider the proxy selected.

Scenario selection (the proxy forwards almost no client headers, so the
trigger rides in the body): put ``MOCK:<scenario>`` in any message text, or
use model ``mock/<scenario>``. Default is ``ok``.

Scenarios: ok, tool, reasoning, empty, empty-then-ok, error-400, error-401,
error-402, error-403-auth, error-403-permission, error-404, error-422,
error-429, error-429-then-ok, error-500, error-503, capacity-429,
duplicate-reasoning, repair-400, stream-error-mid, stream-empty,
stream-no-finish, stream-prompt-fault, malformed-sse, split-frames,
slow-first-byte, bench (20 chunks, 5ms apart), bench-nonstream.

Control plane (never proxied): GET /__mock/health, POST /__mock/reset,
GET /__mock/requests. Recorded auth is redacted to scheme + length; fake
harness keys only, but the mock must never become a credential log.
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_LOCK = threading.Lock()
_REQUESTS: list[dict] = []
_COUNTS: dict[str, int] = {}
_SCENARIO_RE = re.compile(r"MOCK:([a-z0-9][a-z0-9-]*)")


def reset() -> None:
    with _LOCK:
        _REQUESTS.clear()
        _COUNTS.clear()


def requests_log() -> list[dict]:
    with _LOCK:
        return json.loads(json.dumps(_REQUESTS))


def _scenario(body: dict) -> str:
    m = _SCENARIO_RE.search(json.dumps(body))
    if m:
        return m.group(1)
    model = str(body.get("model") or "")
    if model.startswith("mock/"):
        return model[5:]
    return "ok"


def _count(key: str) -> int:
    with _LOCK:
        _COUNTS[key] = _COUNTS.get(key, 0) + 1
        return _COUNTS[key]


def _redact_auth(headers) -> dict:
    out = {}
    auth = headers.get("Authorization") or ""
    if auth:
        scheme = auth.split(" ", 1)[0]
        out["authorization"] = f"{scheme} <redacted len={len(auth)}>"
    if headers.get("x-api-key"):
        out["x-api-key"] = f"<redacted len={len(headers['x-api-key'])}>"
    for name in ("anthropic-version", "anthropic-beta", "HTTP-Referer",
                 "X-Title", "X-OpenRouter-Categories", "Content-Type"):
        if headers.get(name):
            out[name.lower()] = headers[name]
    return out


def _error(status: int, scenario: str) -> tuple[int, dict, dict]:
    table = {
        400: ("invalid_request_error", "mock bad request"),
        401: ("authentication_error", "mock invalid api key"),
        402: ("insufficient_credits", "mock payment required"),
        404: ("not_found_error", "mock model not found"),
        422: ("invalid_request_error", "mock unprocessable"),
        429: ("rate_limit_error", "mock rate limited"),
        500: ("api_error", "mock internal error"),
        503: ("api_error", "mock overloaded"),
    }
    if scenario == "error-403-auth":
        return 403, {"error": {"message": "invalid api key",
                                "type": "authentication_error",
                                "code": "invalid_api_key"}}, {}
    if scenario == "error-403-permission":
        return 403, {"error": {"message": "model not entitled",
                                "type": "permission_error",
                                "code": "permission_denied"}}, {}
    if scenario == "capacity-429":
        # Dahl shape: capacity 429 naming sibling models available now.
        return 429, {"error": {
            "message": "model_concurrency: at concurrency capacity. "
                       "Other models available now: "
                       "zai-org/GLM-5.3-Flash, MiniMaxAI/MiniMax-M2.7",
            "type": "rate_limit_error", "code": "model_concurrency"}}, \
            {"Retry-After": "1"}
    if scenario == "duplicate-reasoning":
        return 400, {"error": {"message": "duplicate field reasoning_content",
                                "type": "invalid_request_error"}}, {}
    typ, msg = table.get(status, ("api_error", "mock error"))
    headers = {"Retry-After": "1"} if status == 429 else {}
    return status, {"error": {"message": msg, "type": typ,
                               "code": status}}, headers


def _chat_body(body: dict, scenario: str) -> dict:
    model = body.get("model") or "mock-model"
    if scenario == "empty":
        message = {"role": "assistant", "content": ""}
        finish = "stop"
    elif scenario == "tool":
        message = {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_mock_1", "type": "function",
            "function": {"name": "get_weather",
                         "arguments": '{"city": "Wigan"}'}}]}
        finish = "tool_calls"
    elif scenario == "reasoning":
        message = {"role": "assistant", "content": "hello from mock",
                   "reasoning_content": "thinking quietly"}
        finish = "stop"
    else:
        message = {"role": "assistant", "content": "hello from mock"}
        finish = "stop"
    return {"id": "chatcmpl-mock", "object": "chat.completion",
            "created": 1700000000, "model": model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7,
                      "total_tokens": 18,
                      "prompt_tokens_details": {"cached_tokens": 3}}}


def _messages_body(body: dict, scenario: str) -> dict:
    model = body.get("model") or "mock-model"
    if scenario == "empty":
        content, stop = [], "end_turn"
    elif scenario == "tool":
        content = [{"type": "tool_use", "id": "toolu_mock_1",
                    "name": "get_weather", "input": {"city": "Wigan"}}]
        stop = "tool_use"
    elif scenario == "reasoning":
        content = [{"type": "thinking", "thinking": "thinking quietly"},
                   {"type": "text", "text": "hello from mock"}]
        stop = "end_turn"
    else:
        content = [{"type": "text", "text": "hello from mock"}]
        stop = "end_turn"
    return {"id": "msg_mock", "type": "message", "role": "assistant",
            "model": model, "content": content, "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 11, "output_tokens": 7,
                      "cache_read_input_tokens": 3}}


def _chat_sse(body: dict, scenario: str) -> list[bytes]:
    model = body.get("model") or "mock-model"

    def chunk(delta, finish=None, usage=None):
        obj = {"id": "chatcmpl-mock", "object": "chat.completion.chunk",
               "created": 1700000000, "model": model,
               "choices": [{"index": 0, "delta": delta,
                            "finish_reason": finish}]}
        if usage:
            obj["usage"] = usage
        return f"data: {json.dumps(obj)}\n\n".encode()

    if scenario == "stream-empty":
        return [chunk({"role": "assistant"}, "stop"), b"data: [DONE]\n\n"]
    if scenario == "bench":
        frames = [chunk({"role": "assistant", "content": ""})]
        frames += [chunk({"content": f"tok{i} "}) for i in range(20)]
        frames += [chunk({}, "stop",
                          {"prompt_tokens": 11, "completion_tokens": 20,
                           "total_tokens": 31}), b"data: [DONE]\n\n"]
        return frames
    frames = [chunk({"role": "assistant", "content": ""})]
    if scenario == "reasoning":
        frames.append(chunk({"reasoning_content": "thinking quietly"}))
    if scenario == "tool":
        frames.append(chunk({"tool_calls": [{
            "index": 0, "id": "call_mock_1", "type": "function",
            "function": {"name": "get_weather", "arguments": ""}}]}))
        frames.append(chunk({"tool_calls": [{
            "index": 0, "function": {"arguments": '{"city": '}}]}))
        frames.append(chunk({"tool_calls": [{
            "index": 0, "function": {"arguments": '"Wigan"}'}}]}))
        frames.append(chunk({}, "tool_calls"))
    elif scenario == "stream-error-mid":
        frames.append(chunk({"content": "partial "}))
        frames.append(b'data: {"error": {"message": "mock mid-stream '
                      b'failure", "type": "rate_limit_error", '
                      b'"code": "rate_limit"}}\n\n')
        return frames
    elif scenario == "stream-prompt-fault":
        frames.append(b'data: {"error": {"message": "content filtered", '
                      b'"type": "content_filter", '
                      b'"code": "content_filtered"}}\n\n')
        return frames
    elif scenario == "malformed-sse":
        frames.append(b"data: {not json\n\n")
        return frames
    else:
        frames.append(chunk({"content": "hello "}))
        if scenario == "stream-no-finish":
            return frames
        frames.append(chunk({"content": "from mock"}))
        frames.append(chunk({}, "stop"))
    frames.append(chunk({}, None,
                        {"prompt_tokens": 11, "completion_tokens": 7,
                         "total_tokens": 18,
                         "prompt_tokens_details": {"cached_tokens": 3}}))
    frames.append(b"data: [DONE]\n\n")
    return frames


def _messages_sse(body: dict, scenario: str) -> list[bytes]:
    model = body.get("model") or "mock-model"

    def ev(name, obj):
        return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()

    frames = [ev("message_start", {"type": "message_start", "message": {
        "id": "msg_mock", "type": "message", "role": "assistant",
        "model": model, "content": [], "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 0}}})]
    if scenario == "stream-empty":
        frames += [ev("message_delta", {"type": "message_delta",
                     "delta": {"stop_reason": "end_turn"},
                     "usage": {"output_tokens": 0}}),
                   ev("message_stop", {"type": "message_stop"})]
        return frames
    if scenario == "stream-error-mid":
        frames.append(ev("error", {"type": "error", "error": {
            "type": "rate_limit_error", "message": "mock mid-stream"}}))
        return frames
    if scenario == "tool":
        frames += [
            ev("content_block_start", {"type": "content_block_start",
               "index": 0, "content_block": {"type": "tool_use",
               "id": "toolu_mock_1", "name": "get_weather", "input": {}}}),
            ev("content_block_delta", {"type": "content_block_delta",
               "index": 0, "delta": {"type": "input_json_delta",
               "partial_json": '{"city": "Wigan"}'}}),
            ev("content_block_stop", {"type": "content_block_stop",
               "index": 0})]
        stop = "tool_use"
    else:
        idx = 0
        if scenario == "reasoning":
            frames += [
                ev("content_block_start", {"type": "content_block_start",
                   "index": 0, "content_block": {"type": "thinking",
                   "thinking": ""}}),
                ev("content_block_delta", {"type": "content_block_delta",
                   "index": 0, "delta": {"type": "thinking_delta",
                   "thinking": "thinking quietly"}}),
                ev("content_block_stop", {"type": "content_block_stop",
                   "index": 0})]
            idx = 1
        frames += [
            ev("content_block_start", {"type": "content_block_start",
               "index": idx, "content_block": {"type": "text",
               "text": ""}}),
            ev("content_block_delta", {"type": "content_block_delta",
               "index": idx, "delta": {"type": "text_delta",
               "text": "hello from mock"}}),
            ev("content_block_stop", {"type": "content_block_stop",
               "index": idx})]
        stop = "end_turn"
    if scenario == "stream-no-finish":
        return frames
    frames += [ev("message_delta", {"type": "message_delta",
                 "delta": {"stop_reason": stop, "stop_sequence": None},
                 "usage": {"output_tokens": 7}}),
               ev("message_stop", {"type": "message_stop"})]
    return frames


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep bench output clean
        pass

    def _send(self, status, payload: bytes, ctype="application/json",
              headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/__mock/health":
            return self._send(200, b'{"ok": true}')
        if self.path == "/__mock/requests":
            return self._send(200, json.dumps(
                {"requests": requests_log()}).encode())
        if self.path.endswith("/models"):
            with _LOCK:
                _REQUESTS.append({"method": "GET", "path": self.path,
                                  "headers": _redact_auth(self.headers),
                                  "body": None})
            return self._send(200, json.dumps({"object": "list", "data": [
                {"id": "mock-model", "object": "model"}]}).encode())
        return self._send(404, b'{"error": {"message": "mock 404"}}')

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if self.path == "/__mock/reset":
            reset()
            return self._send(200, b'{"ok": true}')
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                body = {"_nonobject": body}
        except ValueError:
            body = {"_raw": raw.decode("utf-8", "replace")}
        scenario = _scenario(body)
        with _LOCK:
            _REQUESTS.append({"method": "POST", "path": self.path,
                              "headers": _redact_auth(self.headers),
                              "scenario": scenario, "body": body})
        is_messages = self.path.endswith("/messages")
        stream = bool(body.get("stream"))

        # Stateful / conditional scenarios first.
        n = _count(f"{scenario}:{self.path}")
        if scenario == "empty-then-ok" and n == 1:
            scenario = "stream-empty" if stream else "empty"
        elif scenario in ("empty-then-ok", "error-429-then-ok",
                        "duplicate-reasoning") and n > 1:
            scenario = "ok"
        elif scenario == "repair-400":
            if any(k in body for k in ("reasoning", "reasoning_effort",
                                       "parallel_tool_calls")):
                status, payload, hdrs = _error(400, scenario)
                return self._send(status, json.dumps(payload).encode(),
                                  headers=hdrs)
            scenario = "ok"

        if scenario.startswith("error-") or scenario in (
                "capacity-429", "duplicate-reasoning"):
            status = 403 if "403" in scenario else \
                429 if "429" in scenario else \
                int(scenario.split("-")[1]) if scenario[6:9].isdigit() \
                else 400
            status, payload, hdrs = _error(status, scenario)
            return self._send(status, json.dumps(payload).encode(),
                              headers=hdrs)

        if scenario == "slow-first-byte":
            time.sleep(0.3)
            scenario = "ok"
        if stream:
            frames = _messages_sse(body, scenario) if is_messages \
                else _chat_sse(body, scenario)
            payload = b"".join(frames)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if scenario == "split-frames":
                for i in range(0, len(payload), 7):
                    self.wfile.write(payload[i:i + 7])
                    self.wfile.flush()
            elif scenario == "bench":
                for frame in frames:
                    self.wfile.write(frame)
                    self.wfile.flush()
                    time.sleep(0.005)
            else:
                self.wfile.write(payload)
            return
        payload = _messages_body(body, scenario) if is_messages \
            else _chat_body(body, scenario)
        return self._send(200, json.dumps(payload).encode())


def serve(port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18901)
    args = ap.parse_args()
    srv = serve(args.port)
    print(f"mock upstream on 127.0.0.1:{srv.server_address[1]}", flush=True)
    threading.Event().wait()
