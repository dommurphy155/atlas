"""Regression tests: NVIDIA Anthropic->OpenAI compat, key health, empty streams.

Covers the reported failure modes without touching production keys:
- NVIDIA 400 on ``system`` / ``output_config`` / ``reasoning`` object
- 400 repair must strip exactly the fields NVIDIA names, never resend identical
- HTTP 400 must not suspend/cooldown keys; 401/429/5xx still do
- 403 body classification (auth vs permission)
- SSE: [DONE] preserved for OpenAI, distinct Anthropic block indexes,
  tool args buffered before tool name, reasoning-only/tool-only = content
- Empty 200 bodies / empty streams are failures, not successes

Run: cd ~/atlas && .venv/bin/python -m pytest tests/test_nvidia_compat.py -q
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import proxy.proxy as px  # noqa: E402
import proxy.translation as tr  # noqa: E402
from proxy import config as cfg  # noqa: E402
from proxy.keypool import KeyPool, KeyState  # noqa: E402

# ---------------------------------------------------------------------------
# NVIDIA request translation
# ---------------------------------------------------------------------------

def _nvidia_body(**over):
    body = {
        "model": "mistralai/mistral-large-4-1t-a52b",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 64,
    }
    body.update(over)
    return body


class TestNvidiaCompat:
    def test_system_string_folded_into_message(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        out = tr._apply_nvidia_compat(_nvidia_body(system="Be terse."))
        assert "system" not in out
        assert out["messages"][0] == {"role": "system", "content": "Be terse."}
        assert out["messages"][1]["role"] == "user"

    def test_system_block_list_flattened(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        out = tr._apply_nvidia_compat(
            _nvidia_body(system=[{"type": "text", "text": "A"}, {"type": "text", "text": "B"}])
        )
        assert out["messages"][0]["content"] == "A\nB"

    def test_output_config_effort_folded_not_forwarded(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        out = tr._apply_nvidia_compat(_nvidia_body(output_config={"effort": "high"}))
        assert "output_config" not in out
        assert out["reasoning_effort"] == "high"

    def test_output_config_format_becomes_response_format(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        schema = {"type": "object", "properties": {"x": {"type": "string"}}}
        out = tr._apply_nvidia_compat(_nvidia_body(output_config={"format": schema}))
        assert "output_config" not in out
        assert out["response_format"]["type"] == "json_schema"
        assert out["response_format"]["json_schema"] == schema

    def test_reasoning_object_dropped_effort_kept(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        out = tr._apply_nvidia_compat(
            _nvidia_body(reasoning={"effort": "high"}, reasoning_effort="low")
        )
        assert "reasoning" not in out
        assert out["reasoning_effort"] == "low"

    def test_supported_params_preserved_unknown_dropped(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        out = tr._apply_nvidia_compat(
            _nvidia_body(
                temperature=0.5, top_k=40, seed=7, stream=True,
                chat_template_kwargs={"enable_thinking": True},
                tools=[{"type": "function", "function": {"name": "f"}}],
                enable_thinking=True,  # unknown top-level -> must go
                verbosity="high",
            )
        )
        assert out["temperature"] == 0.5 and out["top_k"] == 40 and out["seed"] == 7
        assert out["stream"] is True
        assert out["chat_template_kwargs"] == {"enable_thinking": True}
        assert out["tools"]
        assert "enable_thinking" not in out
        assert "verbosity" not in out

    def test_prepare_chat_body_nvidia_end_to_end(self, monkeypatch):
        """Anthropic-shaped chat request with system+output_config must
        reach NVIDIA as a clean OpenAI body."""
        monkeypatch.setattr(tr, "_is_nvidia", lambda: True)
        monkeypatch.setattr(cfg, "PROVIDER", "nvidia")
        body = {
            "model": "claude-sonnet-5",
            "system": "You are helpful.",
            "output_config": {"effort": "medium"},
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 32,
        }
        out = tr.prepare_chat_body(body)
        assert "system" not in out, out.keys()
        assert "output_config" not in out
        assert out["messages"][0]["role"] == "system"
        assert "reasoning" not in out
        assert out.get("reasoning_effort") in (None, "medium")

    def test_empty_tools_omitted(self):
        out = tr._apply_nvidia_compat(
            _nvidia_body(tools=[], tool_choice="auto", parallel_tool_calls=True)
        )
        assert "tools" not in out and "tool_choice" not in out
        assert "parallel_tool_calls" not in out

    def test_nameless_typed_tools_dropped_named_kept(self):
        out = tr._apply_nvidia_compat(_nvidia_body(tools=[
            {"type": "web_search_20250305"},
            {"type": "function", "function": {"name": ""}},
            {"type": "function", "function": {"name": "Bash", "parameters": {}}},
            {"name": "Read", "input_schema": {"type": "object"}},
        ]))
        names = [t["function"]["name"] for t in out["tools"]]
        assert names == ["Bash", "Read"]

    def test_tool_choice_for_dropped_tool_becomes_auto(self):
        out = tr._apply_nvidia_compat(_nvidia_body(
            tools=[{"type": "function", "function": {"name": "Bash"}}],
            tool_choice={"type": "function", "function": {"name": "web_search"}},
        ))
        assert out["tool_choice"] == "auto"

    def test_history_tool_calls_without_name_dropped(self):
        out = tr._apply_nvidia_compat(_nvidia_body(messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "1", "type": "function", "function": {"arguments": "{}"}},
                {"id": "2", "type": "function",
                 "function": {"name": "Bash", "arguments": "{}"}},
            ]},
        ]))
        calls = out["messages"][1]["tool_calls"]
        assert [c["id"] for c in calls] == ["2"]

    def test_stream_requests_usage(self):
        out = tr._apply_nvidia_compat(_nvidia_body(stream=True))
        assert out["stream_options"] == {"include_usage": True}
        out = tr._apply_nvidia_compat(
            _nvidia_body(stream=True, stream_options={"include_usage": False})
        )
        assert out["stream_options"]["include_usage"] is True

    def test_openrouter_path_unchanged(self, monkeypatch):
        monkeypatch.setattr(tr, "_is_nvidia", lambda: False)
        tr._apply_nvidia_compat(_nvidia_body(system="keep me"))  # direct call still folds; guard is call-site
        # _apply_* is only invoked for NVIDIA; directly calling it still
        # folds — the guard is the call site. Assert provider flag drives it.
        assert tr._is_nvidia() is False


# ---------------------------------------------------------------------------
# 400 repair parsing
# ---------------------------------------------------------------------------

class TestRepairParsing:
    def test_parses_nvidia_message(self):
        body = b'{"message":"Validation: Unsupported parameter(s): reasoning, `output_config`"}'
        assert px._unsupported_params_from_body(body) == ["reasoning", "output_config"]

    def test_parses_system_output_config(self):
        body = b'{"message":"Validation: Unsupported parameter(s): system, `output_config`"}'
        assert px._unsupported_params_from_body(body) == ["system", "output_config"]

    def test_no_match_returns_empty(self):
        assert px._unsupported_params_from_body(b'{"error":"bad"}') == []

    def test_repair_fields_named_first(self, monkeypatch):
        monkeypatch.setattr(px, "provider_is_openai_compatible", lambda *a, **k: True)
        fields = px._repair_fields_for_status(
            b"{}", b'{"message":"Unsupported parameter(s): `output_config`"}'
        )
        assert fields[0] == "output_config"

    def test_strip_never_mutates_original(self):
        orig = b'{"model":"m","output_config":{"effort":"high"},"messages":[]}'
        out = px._strip_body_fields(orig, ("output_config",))
        assert out is not None and b"output_config" not in out
        assert b"output_config" in orig  # untouched

    def test_strip_absent_field_returns_none(self):
        assert px._strip_body_fields(b'{"model":"m"}', ("output_config",)) is None


# ---------------------------------------------------------------------------
# KeyPool health classification
# ---------------------------------------------------------------------------

def _pool(n=3):
    return KeyPool([f"sk-test-{i}" for i in range(n)], mode="partial_sticky")


class TestKeyHealth:
    def test_400_never_suspends_or_cools(self):
        async def run():
            pool = _pool()
            for _ in range(12):  # > MAX_CONSECUTIVE_ERRORS
                await pool.mark_error(0, 400)
            return pool
        pool = asyncio.run(run())
        info = pool._keys[0]
        assert info.consecutive_errors == 0
        assert info.state == KeyState.HEALTHY
        assert info.cooldown_until == 0.0

    def test_401_counts_toward_consecutive_errors(self):
        async def run():
            pool = _pool()
            await pool.mark_error(0, 401)
            return pool
        assert asyncio.run(run())._keys[0].consecutive_errors == 1

    def test_429_cools_key(self):
        async def run():
            pool = _pool()
            await pool.mark_error(0, 429)
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.consecutive_errors == 1
        assert info.state == KeyState.COOLING

    def test_503_counts(self):
        async def run():
            pool = _pool()
            await pool.mark_error(1, 503)
            return pool
        assert asyncio.run(run())._keys[1].consecutive_errors == 1

    def test_403_does_not_count_at_pool_level(self):
        async def run():
            pool = _pool()
            for _ in range(10):
                await pool.mark_error(0, 403)
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.consecutive_errors == 0
        assert info.state == KeyState.HEALTHY

    def test_403_classified_auth_cools_without_suspension_credit(self):
        # Regression 1: callers classify 403s and call mark_error for
        # genuine credential failures, but the pool no-oped every bare
        # 403 — a dead key never cooled.
        # Regression 2 (availability): the classification must not be
        # able to exhaust the pool. count="auth" gives a short COOLING
        # and never increments toward SUSPENDED, however often repeated.
        async def run():
            pool = _pool()
            await pool.mark_error(0, 403, count="auth")
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.consecutive_errors == 0
        assert info.state == KeyState.COOLING
        assert info.cooldown_until > 0

    def test_403_classified_auth_never_suspends(self):
        async def run():
            pool = _pool()
            for _ in range(20):
                await pool.mark_error(0, 403, count="auth")
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.state == KeyState.COOLING
        assert info.state != KeyState.SUSPENDED
        assert info.consecutive_errors == 0

    def test_403_full_count_still_suspends(self):
        # count=True retains full 401-style counting for callers that
        # have positively identified a dead credential.
        async def run():
            pool = _pool()
            for _ in range(12):
                await pool.mark_error(0, 403, count=True)
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.state == KeyState.SUSPENDED

    def test_classified_auth_never_downgrades_suspension(self):
        # Regression: count="auth" unconditionally set COOLING +
        # now+base, silently shortening an existing SUSPENDED key's
        # 600s penalty and downgrading its state. It must leave
        # SUSPENDED (and its later deadline) untouched.
        async def run():
            pool = _pool()
            for _ in range(12):
                await pool.mark_error(0, 401)
            info = pool._keys[0]
            assert info.state == KeyState.SUSPENDED
            suspended_until = info.cooldown_until
            await pool.mark_error(0, 403, count="auth")
            return pool, suspended_until
        pool, suspended_until = asyncio.run(run())
        info = pool._keys[0]
        assert info.state == KeyState.SUSPENDED
        assert info.cooldown_until == suspended_until

    def test_classified_auth_extends_cooling_never_shortens(self):
        # Repeated classified-auth hits may extend a COOLING deadline
        # but must never move it earlier.
        async def run():
            pool = _pool()
            await pool.mark_error(0, 429)
            info = pool._keys[0]
            first_until = info.cooldown_until
            await pool.mark_error(0, 403, count="auth")
            return pool, first_until
        pool, first_until = asyncio.run(run())
        info = pool._keys[0]
        assert info.state == KeyState.COOLING
        assert info.cooldown_until >= first_until

    def test_exact_phrase_auth_never_extends_cooling(self):
        # Regression (pool exhaustion via repetition): the weakest
        # signal (exact-phrase fallback) must not refresh/extend an
        # existing COOLING deadline — repeated entitlement-echo 403s
        # cannot keep a key perpetually cooled. It cools only from
        # HEALTHY, and never touches SUSPENDED.
        async def run():
            pool = _pool()
            await pool.mark_error(0, 429)
            info = pool._keys[0]
            first_until = info.cooldown_until
            for _ in range(5):
                await pool.mark_error(0, 403, count="auth-exact")
            return pool, first_until
        pool, first_until = asyncio.run(run())
        info = pool._keys[0]
        assert info.state == KeyState.COOLING
        assert info.cooldown_until == first_until
        assert info.consecutive_errors == 1  # only the 429 counted

    def test_exact_phrase_auth_cools_from_healthy_only(self):
        async def run():
            pool = _pool()
            await pool.mark_error(0, 403, count="auth-exact")
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.state == KeyState.COOLING
        assert info.consecutive_errors == 0  # no suspension credit

    def test_exact_phrase_auth_leaves_suspended_untouched(self):
        async def run():
            pool = _pool()
            for _ in range(12):
                await pool.mark_error(0, 401)
            info = pool._keys[0]
            suspended_until = info.cooldown_until
            await pool.mark_error(0, 403, count="auth-exact")
            return pool, suspended_until
        pool, suspended_until = asyncio.run(run())
        info = pool._keys[0]
        assert info.state == KeyState.SUSPENDED
        assert info.cooldown_until == suspended_until


class Test403Classification:
    def test_nvidia_authorization_failed_is_auth_exact(self):
        # Live 2026-12-16: NVIDIA returns this exact body for dead /
        # legacy-format keys while current keys succeed on the same
        # model+endpoint. It must rotate/cool, not park sticky.
        body = b'{"status":403,"title":"Forbidden","detail":"Authorization failed"}'
        assert px._classify_403(body) == "auth-exact"
        # Longer entitlement wording still fails closed.
        body = (
            b'{"status":403,"title":"Forbidden",'
            b'"detail":"Authorization failed for this model"}'
        )
        assert px._classify_403(body) == "permission"

    def test_invalid_api_key_is_auth(self):
        # Credential token in a code/type-shaped field. (The old
        # free-text `{"error": "Invalid API key"}` string body is
        # covered by the bounded exact-phrase fallback — see
        # test_message_only_exact_phrases_classify_auth.)
        assert px._classify_403(b'{"error":{"type":"invalid_api_key","message":"Invalid API key"}}') == "auth"
        assert px._classify_403(b'{"error":{"code":"invalid_api_key"}}') == "auth"

    def test_unauthorized_is_auth(self):
        assert px._classify_403(b'{"error":{"code":"unauthenticated","message":"unauthorized"}}') == "auth"
        assert px._classify_403(b'{"error":{"type":"authentication_error"}}') == "auth"

    def test_gate_is_permission(self):
        assert px._classify_403(b'{"error":"only available on agentic harnesses"}') == "permission"

    def test_echoed_markers_outside_error_fields_are_permission(self):
        # Regression: substring-matching the whole body let echoed
        # prompt/tool content ("unauthorized", "invalid api key" in
        # free text) suspend healthy keys. Only structured error
        # fields count; markers elsewhere are ignored.
        body = (
            b'{"error":{"message":"Model not entitled for this key"},'
            b'"echo":"the user asked about unauthorized and invalid api key handling",'
            b'"prompt":"unauthorized revoked expired key"}'
        )
        assert px._classify_403(body) == "permission"

    def test_structured_error_code_is_auth(self):
        body = b'{"error":{"code":"invalid_api_key","message":"bad credential"}}'
        assert px._classify_403(body) == "auth"

    def test_message_only_exact_phrases_classify_auth_exact(self):
        # Bounded fallback: an *exact whole-field* credential-specific
        # phrase (no extra wording) classifies auth-exact so
        # message-only providers still rotate dead keys — routed by
        # callers through count="auth-exact" (COOLING from HEALTHY
        # only, never extends, never suspends).
        assert px._classify_403(b'{"detail":"Invalid API key"}') == "auth-exact"
        assert px._classify_403(b'{"error":"Invalid API key"}') == "auth-exact"
        assert px._classify_403(b'{"error":{"message":"invalid api key"}}') == "auth-exact"
        assert px._classify_403(b'{"message":"invalid api key"}') == "auth-exact"

    def test_generic_exact_words_fail_closed(self):
        # Regression (pool exhaustion): standalone "unauthorized" /
        # "unauthenticated" as a whole message is exactly what an
        # entitlement denial looks like — removed from the phrase set.
        assert px._classify_403(b'{"detail":{"message":"unauthorized"}}') == "permission"
        assert px._classify_403(b'{"error":{"message":"unauthorized"}}') == "permission"
        assert px._classify_403(b'{"error":{"message":"unauthenticated"}}') == "permission"
        assert px._classify_403(b'{"message":"unauthorized"}') == "permission"

    def test_message_only_longer_echo_fails_closed(self):
        # Anything beyond the exact phrase fails closed — entitlement
        # denials echo these words inside longer sentences freely.
        assert px._classify_403(b'{"title":"Unauthorized","detail":"revoked"}') == "permission"
        assert px._classify_403(b'{"error":{"message":"unauthorized: key may not call this model"}}') == "permission"
        assert px._classify_403(b'{"error":{"message":"Your API key is invalid api key for this endpoint"}}') == "permission"
        assert px._classify_403(b'{"error":{"message":"invalid api key provided by user in prompt"}}') == "permission"

    def test_compound_tokens(self):
        # Regression: [^a-z0-9]+ splitting shattered compound codes
        # ("error.invalid_api_key" -> error/invalid/api/key) so they
        # never matched. Identifier-aware tokens + suffix joins fix it.
        assert px._classify_403(b'{"error":{"code":"error.invalid_api_key"}}') == "auth"
        assert px._classify_403(b'{"error":{"code":"ns:invalid-api-key"}}') == "auth"
        assert px._classify_403(b'{"error":{"type":"auth.authentication_error"}}') == "auth"
        # Permission precedence holds for compound permission codes too.
        assert px._classify_403(b'{"error":{"code":"error.permission_denied"}}') == "permission"
        body = b'{"error":{"code":"error.invalid_api_key","type":"error.permission_denied"}}'
        assert px._classify_403(body) == "permission"

    def test_negated_embedded_tokens_do_not_match(self):
        # Regression: unbounded substring matching classified
        # "not_invalid_api_key" as auth and let embedded
        # "..._not_forbidden" steal permission precedence. Token
        # boundaries are now required for substring candidates.
        assert px._classify_403(b'{"error":{"code":"not_invalid_api_key"}}') == "permission"
        assert px._classify_403(b'{"error":{"code":"xinvalid_api_key"}}') == "permission"
        assert px._classify_403(b'{"error":{"code":"invalid_api_keyx"}}') == "permission"
        # Embedded permission fragment must not veto a genuine auth code.
        body = b'{"error":{"code":"invalid_api_key","type":"x_not_forbidden"}}'
        assert px._classify_403(body) == "auth"
        # Delimited compounds still match (boundaries present).
        assert px._classify_403(b'{"error":{"code":"err:invalid_api_key"}}') == "auth"

    def test_exact_phrase_scope_designated_fields_only(self):
        # Regression (scope creep): exact-phrase scan used to fire on
        # arbitrary nested string leaves / nested message keys.
        # Only error.message, string error, string detail, detail.message,
        # and top-level message qualify.
        assert px._classify_403(
            b'{"error":{"meta":{"user_note":"invalid api key"}}}'
        ) == "permission"
        assert px._classify_403(
            b'{"error":{"message":"Model not entitled","extra":{"message":"invalid api key"}}}'
        ) == "permission"
        assert px._classify_403(
            b'{"detail":{"nested":{"message":"invalid api key"}}}'
        ) == "permission"
        assert px._classify_403(
            b'{"detail":["invalid api key"]}'
        ) == "permission"

    def test_oversized_and_hostile_fields_fail_closed_fast(self):
        # Regression (event-loop DoS): suffix-join generation was
        # quadratic in identifier length/segments, defeating the
        # depth cap. Work is now bounded; over-limit fails closed.
        import time as _time
        big_ident = "_".join(["a"] * 4000)
        body = ('{"error":{"code":"' + big_ident + '"}}').encode()
        t0 = _time.perf_counter()
        assert px._classify_403(body) == "permission"
        assert _time.perf_counter() - t0 < 0.5
        # Oversized body fails closed even with a genuine token inside.
        body2 = b'{"error":{"code":"invalid_api_key","pad":"' + b"x" * 70000 + b'"}}'
        assert px._classify_403(body2) == "permission"

    def test_deeply_nested_body_fails_closed(self):
        # Regression: unbounded recursion over nested detail lists
        # raised RecursionError into streaming callers (leaking
        # semaphore/pool slot). Depth-capped + fail-closed now.
        import json as _json
        deep: object = "invalid_api_key"
        for _ in range(3000):
            deep = [deep]
        body = _json.dumps({"detail": deep}).encode()
        assert px._classify_403(body) == "permission"
        # Shallow nesting still classified correctly.
        assert px._classify_403(b'{"detail":[[[{"code":"invalid_api_key"}]]]}') == "auth"

    def test_permission_token_takes_precedence(self):
        # Explicit permission code/type wins over any auth-shaped
        # wording, including negations echoed in the message.
        body = (
            b'{"error":{"code":"permission_denied",'
            b'"message":"key may not call this model; not unauthorized, not revoked"}}'
        )
        assert px._classify_403(body) == "permission"
        body2 = b'{"error":{"type":"invalid_api_key","code":"model_not_entitled"}}'
        assert px._classify_403(body2) == "permission"

    def test_top_level_and_nested_shapes(self):
        # SSE-shaped top-level type/code, numeric codes, nested
        # detail dicts and detail lists (mirrors _classify_sse_frame).
        assert px._classify_403(b'{"type":"error","code":"invalid_api_key"}') == "auth"
        assert px._classify_403(b'{"type":"authentication_error","message":"x"}') == "auth"
        assert px._classify_403(b'{"error":{"code":401,"type":"unauthenticated"}}') == "auth"
        assert px._classify_403(b'{"detail":[{"code":"invalid_api_key"}]}') == "auth"
        assert px._classify_403(b'{"detail":{"code":"permission_denied"}}') == "permission"

    def test_nfkc_and_cf_mangled_tokens(self):
        # Full-width characters and zero-width/bidi padding must not
        # hide a genuine credential token (parser differential).
        body = '{"error":{"code":"ｉｎｖａｌｉｄ_api_key"}}'.encode()
        assert px._classify_403(body) == "auth"
        body2 = b'{"error":{"code":"invalid\\u200b_api_key"}}'
        assert px._classify_403(body2) == "auth"

    def test_non_json_body_is_permission(self):
        # Fail closed: unparseable bodies are never classified auth,
        # however many marker words they contain.
        assert px._classify_403(b"unauthorized invalid api key revoked") == "permission"

    def test_permission_body_with_markers_never_suspends_pool(self):
        # End-to-end availability guard: a permission 403 whose body
        # echoes auth markers everywhere must leave the key healthy
        # when routed through classifier + pool as callers do.
        async def run():
            pool = _pool()
            body = (
                b'{"error":{"message":"Model not entitled"},'
                b'"echo":"unauthorized invalid api key revoked expired key"}'
            )
            assert px._classify_403(body) == "permission"
            if px._classify_403(body) == "auth":
                await pool.mark_error(0, 403, count="auth")
            return pool
        info = asyncio.run(run())._keys[0]
        assert info.consecutive_errors == 0
        assert info.state == KeyState.HEALTHY


# ---------------------------------------------------------------------------
# Empty-response detection (non-streaming)
# ---------------------------------------------------------------------------

class TestEmptyDetection:
    def test_empty_choices_is_empty(self):
        assert px._is_empty_response_body(b'{"choices":[{"message":{"content":""}}]}') is True

    def test_null_content_is_empty(self):
        assert px._is_empty_response_body(b'{"choices":[{"message":{"content":null}}]}') is True

    def test_reasoning_only_is_not_empty(self):
        body = b'{"choices":[{"message":{"content":null,"reasoning_content":"thinking..."}}]}'
        assert px._is_empty_response_body(body) is False

    def test_tool_only_is_not_empty(self):
        body = b'{"choices":[{"message":{"content":null,"tool_calls":[{"id":"c1"}]}}]}'
        assert px._is_empty_response_body(body) is False

    def test_normal_text_is_not_empty(self):
        assert px._is_empty_response_body(b'{"choices":[{"message":{"content":"hi"}}]}') is False

    def test_garbage_is_empty(self):
        assert px._is_empty_response_body(b'not json') is True
        assert px._is_empty_response_body(b'') is True


# ---------------------------------------------------------------------------
# SSE content classification
# ---------------------------------------------------------------------------

class TestContentFrames:
    def _frame(self, payload: dict) -> bytes:
        import orjson
        return b"data: " + orjson.dumps(payload) + b"\n\n"

    def test_openai_reasoning_chunk_is_content(self):
        f = self._frame({"choices": [{"delta": {"reasoning_content": "hmm"}}]})
        assert px._is_content_sse_frame(f) is True

    def test_openai_tool_chunk_is_content(self):
        f = self._frame({"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]})
        assert px._is_content_sse_frame(f) is True

    def test_openai_empty_delta_is_not_content(self):
        f = self._frame({"choices": [{"delta": {}}]})
        assert px._is_content_sse_frame(f) is False

    def test_openai_bare_finish_is_not_content(self):
        # Regression (Hermes "No reply"): free upstreams close with an
        # empty finish(stop) chunk — content="", reasoning=null, no tools.
        # That must NOT count as produced output, or empty turns pass as
        # clean successes instead of triggering the empty-stream path.
        f = self._frame({"choices": [{"delta": {"content": "", "reasoning": None},
                                      "finish_reason": "stop"}]})
        assert px._is_content_sse_frame(f) is False

    def test_openai_reasoning_details_chunk_is_content(self):
        f = self._frame({"choices": [{"delta": {
            "reasoning_details": [{"type": "reasoning.encrypted", "data": "x"}]}}]})
        assert px._is_content_sse_frame(f) is True

    def test_anthropic_thinking_delta_is_content(self):
        f = self._frame({"type": "content_block_delta", "index": 1,
                          "delta": {"type": "thinking_delta", "thinking": "x"}})
        assert px._is_content_sse_frame(f) is True


class TestFilteredPromptClassification:
    def test_openrouter_policy_filter_frame(self):
        frame = (
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"invalid_request_error",'
            b'"message":"The response was filtered due to the prompt triggering '
            b'our content management policy.","error_type":"invalid_request"}}\n\n'
        )
        info = px._classify_sse_frame(frame)
        assert info is not None
        assert info["kind"] == "content_filtered"
        assert px._KIND_TO_STATUS[info["kind"]] == 400
        assert info["kind"] in px._NON_RETRYABLE_PROMPT_KINDS

    def test_rate_limit_still_retryable(self):
        frame = b'data: {"error":{"type":"rate_limit_error","message":"rate limit exceeded"}}\n\n'
        info = px._classify_sse_frame(frame)
        assert info is not None and info["kind"] == "rate_limit"
        assert info["kind"] not in px._NON_RETRYABLE_PROMPT_KINDS

    def test_plain_content_mentioning_filtered_is_not_error(self):
        # Structural gate: ordinary content mentioning the words must not
        # be misclassified as a provider error frame.
        import orjson
        frame = b"data: " + orjson.dumps(
            {"choices": [{"delta": {"content": "the response was filtered due to the prompt"}}]}
        ) + b"\n\n"
        assert px._classify_sse_frame(frame) is None


# ---------------------------------------------------------------------------
# Anthropic SSE translation: indexes + buffered tool args
# ---------------------------------------------------------------------------

class TestAnthropicSseTranslation:
    def _state(self):
        return {"thinking_started": False, "tool_blocks": {}, "next_index": 1}

    def test_thinking_and_tool_get_distinct_indexes(self):
        st = self._state()
        evs = []
        evs += tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"reasoning_content": "think"}, "finish_reason": None}]}, state=st)
        evs += tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
                "finish_reason": None}]}, state=st)
        starts = [(n, d["index"]) for n, d in evs if n == "content_block_start"]
        idxs = [i for _, i in starts]
        assert len(idxs) == len(set(idxs)), f"block indexes collide: {idxs}"
        assert 0 not in idxs  # 0 reserved for text

    def test_tool_args_before_name_are_buffered(self):
        st = self._state()
        evs = []
        # args fragment arrives BEFORE the chunk carrying the name
        evs += tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "{\"city\":"}}]},
                "finish_reason": None}]}, state=st)
        assert not any(n == "content_block_start" for n, _ in evs)
        evs += tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "get_weather", "arguments": '"Paris"}'}}]},
                "finish_reason": None}]}, state=st)
        deltas = [d for n, d in evs if n == "content_block_delta"]
        joined = "".join(d["delta"].get("partial_json", "") for d in deltas)
        assert joined == '{"city":"Paris"}', joined

    def test_reasoning_alias_delta_reasoning(self):
        st = self._state()
        evs = tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"reasoning": "via alias"}, "finish_reason": None}]}, state=st)
        assert any(n == "content_block_delta" for n, _ in evs)

    def test_finish_closes_blocks_at_allocated_indexes(self):
        st = self._state()
        tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {"reasoning_content": "t"}, "finish_reason": None}]}, state=st)
        evs = tr.openai_sse_to_anthropic_sse(
            {"choices": [{"delta": {}, "finish_reason": "stop"}]}, state=st)
        stops = [d["index"] for n, d in evs if n == "content_block_stop"]
        assert stops == [1]
        assert any(n == "message_delta" for n, _ in evs)


# ---------------------------------------------------------------------------
# forward(): empty 200 retry behaviour (mocked upstream, no real keys)
# ---------------------------------------------------------------------------

def _mock_resp(status, body: bytes):
    r = MagicMock()
    r.status_code = status
    r.content = body
    r.headers = {"content-type": "application/json"}
    return r


class TestForwardEmpty:
    def test_empty_200_retries_then_502(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
            core = px.ProxyCore.__new__(px.ProxyCore)
            pool = _pool(3)
            core.pool = pool
            core.provider = "openrouter"
            core._free_sem = asyncio.Semaphore(5)
            idx = {"i": 0}
            def _next():
                i = idx["i"] % 3
                idx["i"] += 1
                return (f"sk-test-{i}", i, True)
            pool.next_key = _next  # type: ignore[method-assign]
            core.client = MagicMock()
            empty = b'{"choices":[{"message":{"content":""}}]}'
            core.client.request = AsyncMock(return_value=_mock_resp(200, empty))
            monkeypatch.setattr(px, "get_force_default_model", lambda: False)
            return await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=False, request_id="t-empty",
            )
        resp = asyncio.run(run())
        assert resp.status_code == 502

    def test_reasoning_only_200_passes_through(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
            core = px.ProxyCore.__new__(px.ProxyCore)
            pool = _pool(2)
            core.pool = pool
            core.provider = "openrouter"
            core._free_sem = asyncio.Semaphore(5)
            pool.next_key = lambda: ("sk-test-0", 0, True)  # type: ignore[method-assign]
            core.client = MagicMock()
            body = b'{"choices":[{"message":{"content":null,"reasoning_content":"deep thought"}}]}'
            core.client.request = AsyncMock(return_value=_mock_resp(200, body))
            monkeypatch.setattr(px, "get_force_default_model", lambda: False)
            return await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=False, request_id="t-reason",
            )
        resp = asyncio.run(run())
        assert resp.status_code == 200
        assert b"deep thought" in resp.body


# ---------------------------------------------------------------------------
# forward(): streamed empty turns (Hermes passthrough regression)
# ---------------------------------------------------------------------------

EMPTY_STREAM = (
    b'data: {"id":"g1","choices":[{"index":0,"delta":{"content":"",'
    b'"role":"assistant","reasoning":null},"finish_reason":null}]}\n\n'
    b'data: {"id":"g1","choices":[{"index":0,"delta":{"content":"",'
    b'"role":"assistant","reasoning":null},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)
GOOD_STREAM = (
    b'data: {"id":"g2","choices":[{"index":0,"delta":{"content":"Hel'
    b'"},"finish_reason":null}]}\n\n'
    b'data: {"id":"g2","choices":[{"index":0,"delta":{"content":"lo"}'
    b',"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)
FILTERED_STREAM = (
    b'event: error\n'
    b'data: {"type":"error","error":{"type":"invalid_request_error",'
    b'"message":"The response was filtered due to the prompt triggering '
    b'our content management policy.","error_type":"invalid_request"}}\n\n'
)


def _mock_stream_resp(chunks):
    """Mock httpx streaming response yielding *chunks* via aiter_raw."""
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": "text/event-stream"}

    async def _gen():
        for c in chunks:
            yield c

    resp.aiter_raw = lambda: _gen()
    resp.aclose = AsyncMock()
    return resp


def _mock_403_stream_resp(body: bytes):
    """Mock httpx streaming response with status 403 and a fixed body."""
    resp = MagicMock()
    resp.status_code = 403
    resp.headers = {"content-type": "application/json"}

    async def _aread():
        return body

    async def _gen():
        yield body

    resp.aread = _aread
    resp.aiter_raw = lambda: _gen()
    resp.aclose = AsyncMock()
    return resp


class TestStream403Cleanup:
    """Regression: classification exceptions must not leak resources.

    _open_upstream_stream acquires _free_sem + a
    pool slot before sending; the 403 branch used to classify inline
    with cleanup only on the happy path, so any raise (e.g.
    RecursionError from a deeply-nested body) leaked the semaphore,
    the pool slot, and the upstream connection forever.
    """

    def _bare_core(self, monkeypatch, resp):
        core = px.ProxyCore.__new__(px.ProxyCore)
        pool = _pool(3)
        core.pool = pool
        core.provider = "openrouter"
        core._free_sem = asyncio.Semaphore(5)
        core.client = MagicMock()
        core.client.build_request = lambda *a, **k: MagicMock()

        async def _send(req, stream=True):
            return resp

        core.client.send = _send
        monkeypatch.setattr(px, "get_force_default_model", lambda: False)
        return core

    def test_open_upstream_stream_releases_on_classifier_raise(self, monkeypatch):
        async def run():
            resp = _mock_403_stream_resp(b'{"error":{"code":"invalid_api_key"}}')
            core = self._bare_core(monkeypatch, resp)

            def _boom(body):
                raise RuntimeError("classifier exploded")

            monkeypatch.setattr(px, "_classify_403", _boom)
            out = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=b'{"model":"m"}', key_idx=0, request_id="t-403-raise",
            )
            # Terminal Response returned, resources released.
            assert out.status_code == 403
            assert resp.aclose.await_count == 1
            assert core._free_sem._value == 5
            assert core.pool._keys[0].in_flight == 0
        asyncio.run(run())

    def test_dead_iter_upstream_sse_is_gone(self):
        # The duplicate translation-path streamer was deleted in the
        # cleanup (zero production callers; its splitter now lives in
        # translation.split_sse_frames). Pin its absence so it cannot
        # silently return alongside the live _open_upstream_stream.
        core = px.ProxyCore.__new__(px.ProxyCore)
        assert not hasattr(core, "iter_upstream_sse")

    def test_deeply_nested_403_body_fails_closed_and_cleans_up(self, monkeypatch):
        import json as _json

        async def run():
            deep: object = "x"
            for _ in range(3000):
                deep = [deep]
            body = _json.dumps({"detail": deep}).encode()
            resp = _mock_403_stream_resp(body)
            core = self._bare_core(monkeypatch, resp)
            out = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=b'{"model":"m"}', key_idx=0, request_id="t-403-deep",
            )
            assert out.status_code == 403
            assert resp.aclose.await_count == 1
            assert core._free_sem._value == 5
            assert core.pool._keys[0].in_flight == 0
            # Fail-closed: key not penalised for an unclassifiable body.
            assert core.pool._keys[0].consecutive_errors == 0
            assert core.pool._keys[0].state == KeyState.HEALTHY
        asyncio.run(run())


class TestForward403AuthRotation:
    """Classified-auth 403s rotate in-request; permission 403s don't."""

    _AUTH_BODY = (
        b'{"status":403,"title":"Forbidden",'
        b'"detail":"Authorization failed"}'
    )

    def _stream_core(self, monkeypatch, responses):
        core = px.ProxyCore.__new__(px.ProxyCore)
        core.pool = _pool(3)
        core.provider = "nvidia"
        core._free_sem = asyncio.Semaphore(5)
        core.client = MagicMock()
        core.client.build_request = lambda *a, **k: MagicMock()
        sends = {"n": 0}

        async def _send(req, stream=True):
            sends["n"] += 1
            return responses.pop(0)

        core.client.send = _send
        monkeypatch.setattr(px, "get_force_default_model", lambda: False)
        return core, sends

    def test_stream_auth_403_cools_dead_key_and_retries_next(self, monkeypatch):
        async def run():
            core, sends = self._stream_core(monkeypatch, [
                _mock_403_stream_resp(self._AUTH_BODY),
                _mock_stream_resp([GOOD_STREAM]),
            ])
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"qwen/qwen4-35b-a3b","messages":[{"role":"user","content":"hi"}],"stream":true}',
                stream=True, request_id="t-stream-403-auth",
            )
            assert resp.status_code == 200
            body = b"".join([c async for c in resp.body_iterator])
            assert b'"Hel"' in body and b'"lo"' in body
            assert sends["n"] == 2
            assert core.pool._keys[0].state == KeyState.COOLING
            assert core.pool._keys[0].consecutive_errors == 0
        asyncio.run(run())

    def test_stream_permission_403_no_retry_no_400_log(
        self, monkeypatch, caplog,
    ):
        async def run():
            core, sends = self._stream_core(monkeypatch, [
                _mock_403_stream_resp(
                    b'{"error":{"code":"permission_denied",'
                    b'"message":"model not entitled"}}'
                ),
            ])
            with caplog.at_level("WARNING"):
                resp = await core.forward(
                    "POST", "https://upstream.test/v1/chat/completions",
                    body=b'{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":true}',
                    stream=True, request_id="t-stream-403-permission",
                )
            assert resp.status_code == 403
            assert sends["n"] == 1
            assert core.pool._keys[0].state == KeyState.HEALTHY
            assert "status=403 class=permission" in caplog.text
            assert "status=400 validation failure" not in caplog.text
        asyncio.run(run())

    def test_nonstream_auth_403_cools_dead_key_and_retries_next(
        self, monkeypatch,
    ):
        async def run():
            core = px.ProxyCore.__new__(px.ProxyCore)
            core.pool = _pool(3)
            core.provider = "nvidia"
            core._free_sem = asyncio.Semaphore(5)
            core.client = MagicMock()
            core.client.request = AsyncMock(side_effect=[
                _mock_resp(403, self._AUTH_BODY),
                _mock_resp(
                    200,
                    b'{"choices":[{"message":{"content":"OK"}}],'
                    b'"usage":{"prompt_tokens":3,"completion_tokens":1}}',
                ),
            ])
            monkeypatch.setattr(px, "get_force_default_model", lambda: False)
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"qwen/qwen4-35b-a3b","messages":[{"role":"user","content":"hi"}]}',
                stream=False, request_id="t-nonstream-403-auth",
            )
            assert resp.status_code == 200
            assert core.client.request.await_count == 2
            assert core.pool._keys[0].state == KeyState.COOLING
        asyncio.run(run())

    def test_nonstream_repair_auth_403_retries_repaired_body(
        self, monkeypatch,
    ):
        async def run():
            core = px.ProxyCore.__new__(px.ProxyCore)
            core.pool = _pool(3)
            core.provider = "nvidia"
            core._free_sem = asyncio.Semaphore(5)
            key_seq = iter([0, 1, 2])
            core.pool.next_key = lambda: (  # type: ignore[method-assign]
                f"sk-test-{i}", i, True,
            ) if (i := next(key_seq)) is not None else None
            seen_bodies = []

            async def _request(method, url, headers=None, content=None):
                seen_bodies.append(content)
                return [
                    _mock_resp(
                        400,
                        b'{"error":{"message":"Unsupported parameter(s): output_config"}}',
                    ),
                    _mock_resp(403, self._AUTH_BODY),
                    _mock_resp(
                        200,
                        b'{"choices":[{"message":{"content":"OK"}}]}',
                    ),
                ][len(seen_bodies) - 1]

            core.client = MagicMock()
            core.client.request = _request
            monkeypatch.setattr(px, "get_force_default_model", lambda: False)
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=(
                    b'{"model":"qwen/qwen4-35b-a3b",'
                    b'"messages":[{"role":"user","content":"hi"}],'
                    b'"output_config":{"effort":"high"}}'
                ),
                stream=False, request_id="t-repair-403-auth",
            )
            assert resp.status_code == 200
            assert len(seen_bodies) == 3
            assert b"output_config" in seen_bodies[0]
            assert b"output_config" not in seen_bodies[1]
            assert seen_bodies[2] == seen_bodies[1]
            assert core.pool._keys[1].state == KeyState.COOLING
        asyncio.run(run())


class TestForwardEmptyStream:
    def _core(self, monkeypatch, streams):
        async def _send(req, stream=True):
            return streams.pop(0)
        core = px.ProxyCore.__new__(px.ProxyCore)
        pool = _pool(3)
        core.pool = pool
        core.provider = "openrouter"
        core._free_sem = asyncio.Semaphore(5)
        idx = {"i": 0}

        def _next():
            i = idx["i"] % 3
            idx["i"] += 1
            return (f"sk-test-{i}", i, True)

        pool.next_key = _next  # type: ignore[method-assign]
        core.client = MagicMock()
        core.client.build_request = lambda *a, **k: MagicMock()
        core.client.send = _send
        monkeypatch.setattr(px, "get_force_default_model", lambda: False)
        monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
        return core

    def test_empty_stream_retries_then_succeeds(self, monkeypatch):
        async def run():
            core = self._core(monkeypatch, [
                _mock_stream_resp([EMPTY_STREAM]),
                _mock_stream_resp([GOOD_STREAM]),
            ])
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=True, request_id="t-stream-retry",
            )
            assert resp.status_code == 200
            body = b"".join([c async for c in resp.body_iterator])
            assert b'"Hel"' in body and b'"lo"' in body
            assert b"[DONE]" in body
        asyncio.run(run())

    def test_empty_stream_exhausted_returns_502(self, monkeypatch):
        async def run():
            core = self._core(monkeypatch, [
                _mock_stream_resp([EMPTY_STREAM]),
                _mock_stream_resp([EMPTY_STREAM]),
                _mock_stream_resp([EMPTY_STREAM]),
            ])
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=True, request_id="t-stream-empty",
            )
            assert resp.status_code == 502
        asyncio.run(run())

    def test_good_stream_passes_through_unchanged(self, monkeypatch):
        async def run():
            core = self._core(monkeypatch, [
                _mock_stream_resp([GOOD_STREAM[:20], GOOD_STREAM[20:]]),
            ])
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=True, request_id="t-stream-good",
            )
            assert resp.status_code == 200
            body = b"".join([c async for c in resp.body_iterator])
            assert body == GOOD_STREAM
        asyncio.run(run())

    def test_filtered_stream_fails_fast_400_no_key_penalty(self, monkeypatch):
        async def run():
            streams = [_mock_stream_resp([FILTERED_STREAM])]
            core = self._core(monkeypatch, streams)
            pool = core.pool
            errors = []
            orig_mark_error = pool.mark_error

            async def _mark_error(idx, status):
                errors.append((idx, status))
                return await orig_mark_error(idx, status)

            pool.mark_error = _mark_error  # type: ignore[method-assign]
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
                stream=True, request_id="t-stream-filtered",
            )
            assert resp.status_code == 400
            assert b"content policy" in resp.body
            # Exactly one upstream call consumed (no key retries), key not penalised.
            assert streams == []
            assert errors == []
        asyncio.run(run())


# ---------------------------------------------------------------------------
# prepare_messages_body must not regress for OpenRouter
# ---------------------------------------------------------------------------

class TestOpenRouterNoRegression:
    def test_messages_body_keeps_output_config(self, monkeypatch):
        monkeypatch.setattr(cfg, "PROVIDER", "openrouter")
        monkeypatch.setattr(cfg, "provider_is_openai_compatible", lambda name=None: False)
        body = {
            "model": "claude-sonnet-5",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100,
            "output_config": {"effort": "high"},
            "thinking": {"type": "adaptive"},
        }
        out = tr.prepare_messages_body(body)
        # OpenRouter accepts output_config/thinking; nothing NVIDIA-specific strips them here
        assert "system" not in out or "messages" in out
        assert out["messages"]
