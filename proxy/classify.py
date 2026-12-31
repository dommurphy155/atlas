"""Upstream error classification (extracted from proxy.py, Stage 6.1).

Pure move of the structured-error classifier: 403 auth/permission
disambiguation, SSE mid-stream error classification, empty-response
detection, and the 400-repair field tables. Classification is
structured-fields only (never free-text matching) — see the module
comments at each site. ``proxy.py`` re-exports these names; tests and
callers may import from either module.
"""
from __future__ import annotations

import asyncio
import json as _json
import re
import unicodedata
from typing import Any

from .config import (
    NVIDIA_MAX_REPAIR_ATTEMPTS,
    get_default_model,
    get_force_default_model,
    get_logger,
    get_provider,
    get_provider_config,
    provider_is_openai_compatible,
)
from .utils import dumps, loads

log = get_logger(__name__)


def _is_agentic_harness_gate(status: int, body: bytes) -> bool:
    """Identify OpenRouter's agentic-harness eligibility rejection."""
    return (
        status == 403
        and b"only available on agentic harnesses" in body.lower()
    )


# Credential-specific code/type tokens: exact token match on
# error.code / error.type / detail.code / detail.type (and top-level
# type/code for SSE-shaped bodies). These name the *credential*
# failure specifically — unlike free-text message/title wording, which
# an entitlement denial can echo ("not unauthorized", "revoked access
# to this model") and must never classify as auth.
_AUTH_CODE_TOKENS = frozenset({
    "invalid_api_key",
    "invalid-api-key",
    "authentication_error",
    "unauthenticated",
    "invalid_credentials",
    "bad_credentials",
    "expired_api_key",
    "revoked_api_key",
    "api_key_revoked",
    "invalid_access_token",
    "access_token_expired",
})

# Explicit permission/entitlement tokens take precedence over
# everything else, including any auth-shaped wording in messages.
_PERMISSION_CODE_TOKENS = frozenset({
    "permission_denied",
    "permission-denied",
    "forbidden",
    "model_not_entitled",
    "not_entitled",
    "insufficient_permissions",
    "access_denied",
    "quota_exceeded",  # handled as pool-fault elsewhere; never auth here
})

# Identifier-aware split: keep '_' and '-' inside tokens so compound
# codes ("error.invalid_api_key", "ns:permission-denied") survive as
# matchable units instead of shattering into invalid/api/key.
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9_-]+")
_CF_RE = re.compile(r"[​-‏‪-‮⁠-⁤﻿]")

# Bounded fallback for message-only credential failures (providers
# that emit no code/type token): an *exact whole-field* match (after
# NFKC/Cf normalization) against these credential-specific phrases
# classifies as auth — still only via the capped count="auth" COOLING
# path in the pool, so a single hit can never suspend a healthy key.
# Deliberately EXCLUDES generic standalone words ("unauthorized",
# "unauthenticated"): an entitlement denial whose whole message is
# exactly one such word must not cool keys repeatedly. Anything
# longer/echo-shaped fails closed to permission.
_AUTH_EXACT_PHRASES = frozenset({
    "invalid api key",
    "invalid_api_key",
    "invalid-api-key",
    "invalid credentials",
    "bad credentials",
    "invalid authorization",
    # NVIDIA's credential rejection is exactly
    # {"status":403,"title":"Forbidden","detail":"Authorization failed"}.
    # Live pool test 2026-12-16: current-format keys returned 200 for
    # qwen/qwen4-35b-a3b while legacy/short entries returned this body.
    # Whole-field exact match only; longer entitlement text still fails
    # closed to permission.
    "authorization failed",
    "api key revoked",
    "expired api key",
})

_MAX_SCAN_DEPTH = 12
# Work bounds for classification (event-loop DoS guard): a hostile
# upstream body must fail closed cheaply, never burn the loop with
# quadratic suffix joins or unbounded scans.
_MAX_CLASSIFY_BODY_BYTES = 64 * 1024
_MAX_FIELD_CHARS = 512
_MAX_FIELD_TOKENS = 64
_MAX_SUFFIX_SEGMENTS = 8
_BOUNDARY_RE_CACHE: dict[str, re.Pattern] = {}


def _normalize_classifier_field(value: Any) -> str:
    """NFKC-normalize + strip format (Cf) chars, then token-friendly lower.

    Closes parser differentials where a provider (or an echoed string)
    encodes markers with full-width characters, zero-width/bidi
    padding, or BOM variants.
    """
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(int(value)) if float(value).is_integer() else str(value)
    if not isinstance(value, str):
        return ""
    s = unicodedata.normalize("NFKC", value)
    s = _CF_RE.sub("", s)
    return s.strip().lower()


def _boundary_pattern(tok: str) -> re.Pattern:
    """Regex matching tok only at token boundaries (not embedded).

    Negated/embedded forms ("not_invalid_api_key",
    "x_not_forbidden") must not match: a neighbouring [a-z0-9_-]
    character on either side disqualifies the candidate.
    """
    pat = _BOUNDARY_RE_CACHE.get(tok)
    if pat is None:
        pat = re.compile(
            r"(?<![a-z0-9_-])" + re.escape(tok) + r"(?![a-z0-9_-])"
        )
        # Tokens are attacker-influenced (provider error text): cap the
        # cache so a flood of distinct tokens cannot grow it unbounded.
        if len(_BOUNDARY_RE_CACHE) >= 256:
            _BOUNDARY_RE_CACHE.clear()
        _BOUNDARY_RE_CACHE[tok] = pat
    return pat


def _classifier_tokens(value: Any) -> set[str]:
    s = _normalize_classifier_field(value)
    if not s or len(s) > _MAX_FIELD_CHARS:
        return set()
    parts = {t for t in _TOKEN_SPLIT_RE.split(s) if t}
    if len(parts) > _MAX_FIELD_TOKENS:
        return set()
    extra: set[str] = set()
    for part in parts:
        if len(part) > 128:
            continue
        segs = [seg for seg in part.replace("-", "_").split("_") if seg]
        if len(segs) > _MAX_SUFFIX_SEGMENTS:
            continue
        # Compound forms via suffix joins, so "error.invalid_api_key"
        # matches via "invalid_api_key". Bounded: <=8 segments, <=128
        # chars per part — no quadratic blowup on hostile identifiers.
        # Suffix joins are offered ONLY for the whole part or joins
        # starting at the part boundary nearest a namespace separator
        # already encoded in `s`: a mid-identifier suffix such as
        # "invalid_api_key" inside "not_invalid_api_key" is a negated
        # embedding, not a compound code, and must not match. Whole-
        # part joins are safe (exact-match sets handle them); suffix
        # joins require the preceding char in `s` to be a namespace
        # delimiter (. : /) or start-of-string.
        for i in range(len(segs)):
            joined_u = "_".join(segs[i:])
            joined_h = "-".join(segs[i:])
            if i == 0:
                extra.add(joined_u)
                extra.add(joined_h)
                continue
            # Find this suffix occurrence preceded by a delimiter.
            pat_u = _boundary_pattern(joined_u)
            pat_h = _boundary_pattern(joined_h)
            if pat_u.search(s):
                extra.add(joined_u)
            if pat_h.search(s):
                extra.add(joined_h)
    # Boundary-delimited substring candidates: a known token embedded
    # between non-identifier delimiters ("ns:permission-denied",
    # "error.invalid_api_key") matches; embedded inside a larger
    # identifier ("not_invalid_api_key") does not.
    for tok in _AUTH_CODE_TOKENS | _PERMISSION_CODE_TOKENS:
        if tok in s and _boundary_pattern(tok).search(s):
            extra.add(tok)
    return parts | extra


def _classifier_exact_tokens(value: Any) -> set[str]:
    """Whole normalized value as one token (for code/type fields)."""
    s = _normalize_classifier_field(value)
    return {s} if s else set()


def _classify_403(body: bytes) -> str:
    """Structured 403 classification — credential tokens first.

    Returns:
      ``"auth"`` — a *credential-specific* code/type token
        (``invalid_api_key``, ``authentication_error``,
        ``unauthenticated``, …) matched in structured error fields.
        Callers use ``count="auth"`` (COOLING, extendable, never
        suspension credit).
      ``"auth-exact"`` — no token, but an *exact whole-field* match
        of a designated message/detail field against a strong
        credential-specific phrase (``"invalid api key"``, …).
        Weakest signal: callers use ``count="auth-exact"`` (COOLING
        from HEALTHY only; never extends a deadline), so repeated
        entitlement echoes cannot keep a key perpetually cooled,
        while message-only providers still rotate dead keys.
      ``"permission"`` — everything else, including longer/echo
        text, HTTP-generic titles, oversized/hostile bodies, and
        any explicit permission token (which takes precedence).

    Extraction mirrors ``_classify_sse_frame`` for code/type fields
    (nested ``error.*``, top-level ``type``/``code``/``status``,
    ``detail`` dicts/lists; depth- and size-capped, fail-closed).
    Compound tokens, numeric codes, and NFKC/Cf-mangled tokens are
    handled. Token matching requires identifier boundaries, so
    negated embeddings (``not_invalid_api_key``) never classify.
    """
    if body is None or len(body) > _MAX_CLASSIFY_BODY_BYTES:
        return "permission"
    try:
        obj = _json.loads(body)
    except Exception:
        return "permission"
    if not isinstance(obj, dict):
        return "permission"

    auth_found = False
    perm_found = False
    exact_phrase_found = False

    def _scan_codeish(value: Any) -> None:
        nonlocal auth_found, perm_found
        for tok in _classifier_exact_tokens(value):
            if tok in _AUTH_CODE_TOKENS:
                auth_found = True
            if tok in _PERMISSION_CODE_TOKENS:
                perm_found = True
        # Compound tokens: identifier-aware split parts + bounded
        # suffix joins + boundary-delimited substrings.
        for tok in _classifier_tokens(value):
            if tok in _AUTH_CODE_TOKENS:
                auth_found = True
            if tok in _PERMISSION_CODE_TOKENS:
                perm_found = True

    def _scan_text_exact(value: Any) -> None:
        nonlocal exact_phrase_found
        # Whole-field exact match only — substring/echo content in a
        # longer message never qualifies. Applied ONLY to designated
        # fields (see _classify_403 body below), never to arbitrary
        # nested string leaves.
        s = _normalize_classifier_field(value)
        if s and s in _AUTH_EXACT_PHRASES:
            exact_phrase_found = True

    def _scan_code_container(container: Any, depth: int = 0) -> None:
        # Depth-capped recursive walk for code/type fields ONLY.
        # A hostile deeply-nested upstream body must fail closed,
        # never RecursionError into streaming callers.
        if depth > _MAX_SCAN_DEPTH:
            return
        if isinstance(container, dict):
            _scan_codeish(container.get("code"))
            _scan_codeish(container.get("type"))
            _scan_codeish(container.get("error_code"))
            _scan_codeish(container.get("error_type"))
            for nested in container.values():
                if isinstance(nested, (dict, list)):
                    _scan_code_container(nested, depth + 1)
        elif isinstance(container, list):
            for item in container:
                _scan_code_container(item, depth + 1)

    try:
        _scan_code_container(obj.get("error"))
        _scan_code_container(obj.get("detail"))
        # Top-level fields for SSE-shaped / flat error bodies.
        _scan_codeish(obj.get("type"))
        _scan_codeish(obj.get("code"))
        _scan_codeish(obj.get("status_code"))
        _scan_codeish(obj.get("error_code"))
        _scan_codeish(obj.get("error_type"))
        # Exact-phrase fallback: designated fields ONLY —
        #   error.message (error is dict), error itself (string),
        #   detail (string), top-level message.
        # NOTE: title is deliberately excluded — HTTP-generic titles
        # ("Unauthorized", "Forbidden") say nothing credential-specific.
        err = obj.get("error")
        if isinstance(err, dict):
            _scan_text_exact(err.get("message"))
        elif isinstance(err, str):
            _scan_text_exact(err)
        detail = obj.get("detail")
        if isinstance(detail, str):
            _scan_text_exact(detail)
        elif isinstance(detail, dict):
            _scan_text_exact(detail.get("message"))
        _scan_text_exact(obj.get("message"))
    except RecursionError:
        return "permission"
    except Exception:
        return "permission"

    if perm_found:
        return "permission"
    if auth_found:
        return "auth"
    if exact_phrase_found:
        return "auth-exact"
    return "permission"


def _is_empty_response_body(data: bytes) -> bool:
    """True when a non-streaming 200 body carries no usable assistant output.

    Reasoning-only (``reasoning_content``) and tool-call-only
    (``tool_calls``) responses are *valid* output and return False.
    Malformed/empty bodies return True so the caller can retry on the
    next key / fail loudly instead of presenting an empty turn as a
    successful completion.
    """
    if not data:
        return True
    try:
        obj = loads(data)
    except Exception:
        return True
    if not isinstance(obj, dict):
        return True
    choices = obj.get("choices")
    if not choices:
        # Anthropic-shaped or Responses-shaped bodies pass through
        # untouched; only judge OpenAI chat shapes here.
        if obj.get("type") == "message" or "output" in obj:
            return False
        return True
    for ch in choices:
        if not isinstance(ch, dict):
            continue
        msg = ch.get("message") or {}
        if msg.get("tool_calls"):
            return False
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return False
        if isinstance(content, list) and content:
            return False
        for rk in ("reasoning_content", "reasoning", "thinking"):
            v = msg.get(rk)
            if isinstance(v, str) and v.strip():
                return False
        if ch.get("text"):
            return False
    return True


def _unsupported_params_from_body(data: bytes) -> list[str]:
    """Parse NVIDIA's ``Unsupported parameter(s): ...`` 400 message.

    Returns the named offending fields so the repair pass removes
    exactly those — never an identical resend. Falls back to an empty
    list when the body has no parseable field list.
    """
    import re

    try:
        text = data.decode("utf-8", errors="ignore")
    except Exception:
        return []
    m = re.search(r"Unsupported parameter\(s\)\s*:\s*([^\"]+)", text, re.I)
    if not m:
        m = re.search(r"[Uu]nsupported parameter\(s\)\s*:\s*([^\n}]+)", text)
    if not m:
        return []
    raw = m.group(1)
    fields: list[str] = []
    for tok in re.findall(r"`?([A-Za-z_][A-Za-z0-9_]*)`?", raw):
        if tok.lower() not in ("and", "or", "parameter", "parameters"):
            fields.append(tok)
    return fields


async def _quiet_cleanup(fn, *args, what: str = "cleanup", rid: str = "") -> None:
    """Run a cleanup callable, logging (not swallowing) any failure at debug level.

    Used for best-effort resource teardown (aclose/release/semaphore) where a
    failure must not mask the primary error but should still be visible when
    debugging. Replaces bare `except Exception: pass` blocks.
    """
    try:
        result = fn(*args)
        if asyncio.iscoroutine(result):
            await result
    except Exception as e:  # noqa: BLE001 - intentional best-effort cleanup
        log.debug("req=%s %s failed: %s", rid, what, e)


def _enforce_default_model(body: bytes | None,
                           provider: str | None = None,
                           routed_model: str | None = None) -> bytes | None:
    """Authoritative provider/model override.

    Every outgoing upstream payload passes through here. When
    get_force_default_model() is enabled (default), the `model` field — if present
    in the JSON body — is unconditionally replaced with the active provider's
    hardcoded default model. This guarantees that client-supplied model
    names (e.g. "claude-sonnet-5") can never reach the upstream provider
    regardless of endpoint, streaming mode, or provider. Returns the body
    unchanged if it is None or not JSON.

    Per-request routing (proxy/routing.py): when *routed_model* is set
    (an authorised ``_atlas_route``), that exact model wins and the
    force-default override is bypassed for this request only. The
    internal ``_atlas_route`` field itself is always stripped here as
    defence in depth, even on paths that never extracted it.
    """
    if body is None:
        return body
    try:
        parsed = loads(body)
    except Exception:
        return body
    if not isinstance(parsed, dict):
        return body
    stripped = "_atlas_route" in parsed
    if stripped:
        parsed.pop("_atlas_route", None)
    if routed_model:
        parsed["model"] = routed_model
        return dumps(parsed)
    active = get_provider()
    provider = provider or active
    # Zero-arg call on the active-provider path preserves the historical
    # seam (tests monkeypatch get_force_default_model/get_default_model).
    force = (get_force_default_model() if provider == active
             else get_force_default_model(provider))
    if not force or "model" not in parsed:
        return dumps(parsed) if stripped else body
    # Dahl capacity fallback rewrites the model to another Dahl model
    # Dahl itself reported available. Preserve only that explicit
    # whitelist; client model names still never reach upstream.
    if provider == "dahl" and parsed.get("model") in get_provider_config("dahl").free_tier_models:
        return dumps(parsed) if stripped else body
    parsed["model"] = (get_default_model() if provider == active
                       else get_default_model(provider))
    return dumps(parsed)


# ---------------------------------------------------------------------------
# 400 repair-and-retry: after an upstream HTTP 400, resend a *copy* of the
# payload with suspected-incompatible fields progressively removed.  The
# first attempt is always sent exactly as translated (no field removal).
# ---------------------------------------------------------------------------
def _repair_fields_for_status(body: bytes | None, error_body: bytes,
                              provider: str | None = None) -> list[str]:
    """Fields to strip for the next repair attempt, in order.

    NVIDIA names the offending fields in its 400 body
    (``Unsupported parameter(s): reasoning, `output_config` ``) — strip
    exactly those, cumulatively. When the body carries no parseable
    field list, fall back to the conservative cumulative order below so
    a repair is still *meaningfully different* from the last attempt.
    """
    named = _unsupported_params_from_body(error_body or b"")
    # *provider* is the request's effective (possibly routed) provider;
    # None keeps the historical active-provider behaviour.
    if provider_is_openai_compatible(provider):
        max_steps = max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
        fallback: list[str] = [
            "output_config",
            "reasoning",
            "system",
            "reasoning_effort",
            "verbosity",
            "structured_outputs",
        ]
        return (named or fallback)[:max_steps]
    return named or list(_400_REPAIR_FIELDS)


_400_REPAIR_FIELDS: tuple[str, ...] = (
    "reasoning",
    "reasoning_effort",
    "parallel_tool_calls",
)
_400_REPAIR_MAX_ATTEMPTS: int = 3  # total upstream attempts incl. original


def _strip_body_fields(
    body: bytes | None, fields: tuple[str, ...]
) -> bytes | None:
    """Return a copy of *body* with the given top-level fields removed.

    Returns re-serialised bytes if any field was removed, else None
    (so callers know not to retry with an identical payload).  The input
    is never mutated; non-JSON / non-dict bodies return None.
    """
    if body is None:
        return None
    try:
        parsed = loads(body)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    changed = False
    for f in fields:
        if f in parsed:
            parsed.pop(f)
            changed = True
    if not changed:
        return None
    return dumps(parsed)


# --- atlas-sse-error-classification-patch v1 ---
def _classify_sse_frame(frame: bytes) -> dict | None:
    """
    Structurally classify a single SSE frame as either a provider error
    event, or ordinary content (return None).

    This function NEVER substring-matches the raw frame text. It only
    inspects:
      - the SSE `event:` field name (e.g. "error")
      - the JSON payload of the `data:` field, and only well-known error
        shape keys within it: top-level "type"=="error", a nested "error"
        object, or an OpenAI-style top-level "error" object.

    Ordinary content frames (content_block_delta, message text, tool-call
    argument deltas, etc.) do not have this shape and are always returned
    as None, regardless of what English words their content contains
    (e.g. "concurrently", "worker", "capacity", "rpm" in model output).

    Returns a dict {"kind": str, "raw_type": str|None, "message": str,
    "code": Any} for a genuine structured error frame, else None.
    """
    event_name = None
    data_raw = None
    for line in frame.split(b"\n"):
        line = line.strip(b"\r")
        if line.startswith(b"event:"):
            event_name = line[len(b"event:"):].strip().decode("utf-8", "ignore")
        elif line.startswith(b"data:"):
            piece = line[len(b"data:"):].strip()
            data_raw = piece if data_raw is None else data_raw + piece

    is_named_error_event = event_name == "error"

    obj = None
    if data_raw and data_raw != b"[DONE]":
        try:
            obj = _json.loads(data_raw)
        except Exception:
            obj = None

    if not isinstance(obj, dict):
        # A named `event: error` with a non-JSON/empty body is still
        # structurally an error event (rare, but don't silently swallow it).
        if is_named_error_event:
            return {"kind": "generic_error", "raw_type": None, "message": "", "code": None}
        return None

    top_type = obj.get("type")
    err_obj = obj.get("error") if isinstance(obj.get("error"), dict) else None

    # Structural gate: only proceed if this frame is actually shaped like an
    # error (named error event, top-level type=="error", or an "error" key).
    # A content_block_delta / text / tool-call-argument frame never matches
    # this shape, so it falls through untouched no matter its text content.
    if not is_named_error_event and top_type != "error" and err_obj is None:
        return None

    err_type = ""
    err_message = ""
    err_code = None
    if err_obj:
        err_type = str(err_obj.get("type") or "").lower()
        err_message = str(err_obj.get("message") or "")
        err_code = err_obj.get("code")
    elif top_type == "error":
        err_message = str(obj.get("message") or "")

    hay = (err_type + " " + err_message).lower()

    def _has(*words: str) -> bool:
        return any(w in hay for w in words)

    if _has(
        "filtered due to the prompt", "content management policy",
        "content policy", "content filtered", "policy_violation",
        "policy violation",
    ) or err_type in ("invalid_request_error", "content_policy_violation"):
        # Deterministic prompt rejection: retrying keys can never help,
        # and the key itself is healthy. Must be checked before the
        # generic branches below (invalid_request_error alone is broad,
        # but paired with a filter/policy message — or as the exact
        # OpenRouter filter type — it is a prompt fault, not a key fault).
        if _has(
            "filtered due to the prompt", "content management policy",
            "content policy", "content filtered", "policy_violation",
            "policy violation",
        ) or err_type == "content_policy_violation":
            kind = "content_filtered"
        elif err_type == "invalid_request_error":
            kind = "content_filtered"
        else:
            kind = "generic_error"
    elif _has(
        "context_length", "context length", "too many tokens",
        "maximum context", "prompt is too long", "input length",
        "token limit", "context_length_exceeded",
    ):
        kind = "context_length"
    elif _has("rate_limit", "rate limit", "tpm", "rpm", "too many requests"):
        kind = "rate_limit"
    elif _has("concurrent", "concurrency", "max_concurrent"):
        kind = "concurrency"
    elif _has("idle timeout", "upstream idle", "idle_timeout"):
        kind = "idle_timeout"
    elif _has(
        "overloaded", "resourceexhausted", "resource_exhausted",
        "capacity", "unavailable", "server_error",
    ):
        kind = "overloaded"
    else:
        kind = "generic_error"

    return {"kind": kind, "raw_type": err_type or top_type, "message": err_message, "code": err_code}


def _is_content_sse_frame(frame: bytes) -> bool:
    """
    Structurally determine whether an SSE frame carries *visible* content
    for the Anthropic /messages protocol.

    Unlike the previous substring approach (``b'"text"' in frame`` or
    ``b'content_block_delta' in frame``), this parses the frame's data:
    JSON and inspects only the ``type`` / ``delta.type`` fields.  A model
    that happens to mention the word "text" inside a tool_use input, a
    thinking block, or any other non-content-bearing event will not produce
    a false positive here.

    Returns True for:
      - content_block_delta with delta.type == "text_delta" or
        delta.type == "input_json_delta" (visible assistant content)
      - content_block_start with any content_block.type that carries
        visible output (text, tool_use, etc.)
      - message_start (the assistant has begun emitting, so the stream
        produced something meaningful even if no delta arrived)
    """
    if b"data:" not in frame:
        return False
    data_raw = None
    for line in frame.split(b"\n"):
        line = line.strip(b"\r")
        if line.startswith(b"data:"):
            data_raw = line[5:].strip()
            break
    if not data_raw or data_raw == b"[DONE]":
        return False
    try:
        obj = _json.loads(data_raw)
    except Exception:
        return False
    if not isinstance(obj, dict):
        return False
    etype = obj.get("type", "")
    if etype == "content_block_delta":
        delta = obj.get("delta") or {}
        dt = delta.get("type", "")
        # text_delta carries visible text; input_json_delta carries
        # partial tool-call arguments; thinking_delta is valid
        # reasoning-only output — all three are assistant content.
        return dt in ("text_delta", "input_json_delta", "thinking_delta")
    if etype == "content_block_start":
        block = obj.get("content_block") or {}
        bt = block.get("type", "")
        # text, tool_use and thinking blocks all represent assistant output
        return bt in ("text", "tool_use", "thinking")
    if etype == "message_start":
        return True
    # OpenAI-shaped chunks (NVIDIA upstream passthrough on
    # /v1/chat/completions): any chunk carrying content, reasoning or
    # tool calls counts as produced output.
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") or {}
            if delta.get("content") or delta.get("tool_calls"):
                return True
            if delta.get("reasoning_content") or delta.get("reasoning"):
                return True
            # Reasoning-only chunks (incl. encrypted reasoning_details) are
            # produced output — mirrors _is_empty_response_body, which
            # treats reasoning-only turns as valid. Without this, a
            # thinking-only stream would be misclassified empty.
            if delta.get("reasoning_details"):
                return True
            # NOTE: bare finish_reason is NOT content. Free upstreams
            # intermittently close with an empty finish(stop) chunk
            # (content="", reasoning=null, no tool_calls); counting that
            # as content hid empty turns as clean successes (Hermes
            # "No reply"). The finish chunk alone proves nothing.
    return False


# Maps mid-stream SSE error kinds (from ``_classify_sse_frame``) to HTTP
# status codes used for key-pool health bookkeeping (``mark_error``).
# Hoisted to module level — was previously redefined inline on every
# mid-stream error frame in ``event_generator``.
_KIND_TO_STATUS: dict[str, int] = {
    "rate_limit": 429,
    "concurrency": 429,
    "idle_timeout": 408,
    "overloaded": 503,
    "context_length": 400,
    # Prompt-policy refusal: surface as 400 (request fault), never 502.
    # Callers must not mark_error/retry keys for this kind.
    "content_filtered": 400,
    "generic_error": 502,
}

# Kinds that are prompt/request faults, not key faults: deterministic for
# the same body, so retrying on another key cannot succeed.
_NON_RETRYABLE_PROMPT_KINDS = frozenset({"content_filtered", "context_length"})


