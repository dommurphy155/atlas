"""Tool-call probes + detect-and-connect against mock HTTP servers (Builder E)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from localmodels import probes


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _ChatHandler(BaseHTTPRequestHandler):
    mode = "good"  # good | text_only | bad_args | bad_round_trip
    seen_auth = None

    def log_message(self, *a):  # silence
        pass

    def _json(self, obj, status=200):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        type(self).seen_auth = self.headers.get("Authorization")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        msgs = body.get("messages") or []
        blob = json.dumps(msgs)
        if self.path == "/v1/messages":  # Anthropic shape (Atlas proxy path)
            if "tool_result" in blob and "Which city" not in blob:
                return self._json({"content": [{"type": "text",
                                                "text": "It is 21 degrees."}]})
            if "Which city" in blob:
                return self._json({"content": [{"type": "text", "text": "Paris"}]})
            return self._json({"content": [{"type": "tool_use", "id": "toolu_1",
                                            "name": "get_weather",
                                            "input": {"city": "Paris",
                                                      "units": "celsius"}}],
                               "stop_reason": "tool_use"})
        if any(m.get("role") == "tool" for m in msgs) and "Which city" not in blob:
            text = "No idea." if self.mode == "bad_round_trip" else "It is 21°C."
            return self._json({"choices": [{"message": {"role": "assistant",
                                                        "content": text}}]})
        if "Which city" in blob:
            return self._json({"choices": [{"message": {"role": "assistant",
                                                        "content": "Paris"}}]})
        if self.mode == "text_only":
            return self._json({"choices": [{"message": {
                "role": "assistant", "content": "Paris is probably sunny."}}]})
        args = ('{"city": 123, "units": "kelvin"}' if self.mode == "bad_args"
                else '{"city": "Paris", "units": "celsius"}')
        return self._json({"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {
                "name": "get_weather", "arguments": args}}]}}]})


def _probe(mode, **kw):
    cls = type("H", (_ChatHandler,), {"mode": mode})
    srv, url = _serve(cls)
    try:
        return probes.run_tool_call_probe(url, "test-model", "sekret", **kw), cls
    finally:
        srv.shutdown()


def test_probe_pass_upgrades_verification():
    result, cls = _probe("good")
    assert result["passed"] is True
    assert [c["name"] for c in result["checks"]] == [
        "structured_tool_call", "args_valid_json_schema",
        "tool_result_round_trip", "multi_turn"]
    assert all(c["passed"] for c in result["checks"])
    assert result["verification_level"] == "probe_verified"
    assert result["verification_upgraded"] is True
    assert result["latency_ms"] >= 0 and result["error"] is None
    assert cls.seen_auth == "Bearer sekret"


def test_probe_text_only_fails_without_upgrade():
    result, _ = _probe("text_only", current_verification="card_claim")
    assert result["passed"] is False
    assert result["checks"][0]["passed"] is False
    assert result["verification_level"] == "card_claim"  # unchanged, not upgraded
    assert result["verification_upgraded"] is False


def test_probe_bad_args_fails_schema_check():
    result, _ = _probe("bad_args")
    assert result["passed"] is False
    assert result["checks"][0]["passed"] is True
    assert result["checks"][1]["name"] == "args_valid_json_schema"
    assert result["checks"][1]["passed"] is False
    assert result["verification_level"] == "unverified"


def test_probe_bad_round_trip_fails():
    result, _ = _probe("bad_round_trip")
    assert result["passed"] is False
    assert [c["passed"] for c in result["checks"]] == [True, True, False]


def test_probe_unreachable_is_failed_check_not_exception():
    result = probes.run_tool_call_probe("http://127.0.0.1:1", "m", timeout=2)
    assert result["passed"] is False
    assert result["error"]
    assert result["verification_level"] == "unverified"


def test_probe_via_atlas_proxy_anthropic_shape():
    srv, url = _serve(_ChatHandler)
    try:
        result = probes.probe_via_atlas_proxy(url, "test-model")
    finally:
        srv.shutdown()
    assert result["passed"] is True
    assert result["shape"] == "anthropic"
    assert result["verification_level"] == "probe_verified"


# --- detect-and-connect ----------------------------------------------------

def _runtime_handler(kind):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, status=200):
            raw = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                return self._json({"data": [{"id": "default"},
                                            {"id": f"{kind}-model",
                                             "owned_by": kind}]})
            if self.path == "/api/version" and kind == "ollama":
                return self._json({"version": "0.9.0"})
            if self.path == "/api/v0/models" and kind == "lm_studio":
                return self._json({"data": [{"id": "lm_studio-model"}]})
            if self.path == "/props" and kind == "llama_server":
                return self._json({"total_slots": 1, "model_path": "/x.gguf"})
            return self._json({"error": "nope"}, 404)
    return H


def test_detect_existing_runtimes_identifies_kinds_and_suggests_custom():
    servers, candidates = [], []
    for kind in ("ollama", "lm_studio", "llama_server"):
        srv, url = _serve(_runtime_handler(kind))
        servers.append(srv)
        candidates.append((srv.server_address[1], "openai_compatible"))
    candidates.append((1, "ollama"))  # closed port: skipped
    try:
        found = probes.detect_existing_runtimes(candidates=candidates, timeout=2)
    finally:
        for s in servers:
            s.shutdown()
    assert [f["kind"] for f in found] == ["ollama", "lm_studio", "llama_server"]
    ollama = found[0]
    assert ollama["version"] == "0.9.0"
    assert ollama["models"] == ["ollama-model"]  # phantom 'default' filtered
    assert any("32K" in w for w in ollama["warnings"])  # context-default warning
    assert ollama["connect_suggestion"] == {
        "source": "custom", "base_url": ollama["base_url"],
        "model": "ollama-model", "models": ["ollama-model"]}
    assert ollama["base_url"].endswith("/v1")
    assert found[1]["warnings"] == [] and found[2]["warnings"] == []
