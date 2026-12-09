"""ProxyCore — HTTP forwarding, SSE streaming, connection pool."""

from __future__ import annotations

import asyncio
import json as _json
import re
import sys
import time
import unicodedata
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse

from .config import (
    CONNECT_TIMEOUT,
    get_force_default_model,
    FREE_MODEL_MAX_CONCURRENT,
    HEALTH_CHECK_INTERVAL,
    KEEPALIVE_EXPIRY,
    MAX_CONNECTIONS,
    MAX_KEEPALIVE_CONNECTIONS,
    MAX_RETRIES,
    MAX_RESPONSE_BYTES,
    get_models_url,
    POOL_TIMEOUT,
    PREWARM_INTERVAL,
    PROXY_KEEPALIVE_SECONDS,
    READ_TIMEOUT,
    EMPTY_RESPONSE_MAX_RETRIES,
    NVIDIA_MAX_REPAIR_ATTEMPTS,
    PROVIDER,
    RETRY_STATUSES,
    STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_IDLE_TIMEOUT,
    UPSTREAM_REFERER,
    UPSTREAM_TITLE,
    WRITE_TIMEOUT,
    get_default_model,
    get_logger,
    provider_is_openai_compatible,
)
from .keypool import KeyPool
from .utils import dumps, is_openai_done_frame, loads
from . import prettylog as pl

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


def _unsupported_params_from_body(data: bytes) -> List[str]:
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
    fields: List[str] = []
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


def _enforce_default_model(body: Optional[bytes]) -> Optional[bytes]:
    """Authoritative provider/model override.

    Every outgoing upstream payload passes through here. When
    get_force_default_model() is enabled (default), the `model` field — if present
    in the JSON body — is unconditionally replaced with the active provider's
    hardcoded default model. This guarantees that client-supplied model
    names (e.g. "claude-sonnet-5") can never reach the upstream provider
    regardless of endpoint, streaming mode, or provider. Returns the body
    unchanged if it is None or not JSON.
    """
    if not get_force_default_model() or body is None:
        return body
    try:
        parsed = loads(body)
    except Exception:
        return body
    if not isinstance(parsed, dict):
        return body
    if "model" not in parsed:
        return body
    parsed["model"] = get_default_model()
    return dumps(parsed)


# ---------------------------------------------------------------------------
# 400 repair-and-retry: after an upstream HTTP 400, resend a *copy* of the
# payload with suspected-incompatible fields progressively removed.  The
# first attempt is always sent exactly as translated (no field removal).
# ---------------------------------------------------------------------------
def _repair_fields_for_status(body: Optional[bytes], error_body: bytes) -> List[str]:
    """Fields to strip for the next repair attempt, in order.

    NVIDIA names the offending fields in its 400 body
    (``Unsupported parameter(s): reasoning, `output_config` ``) — strip
    exactly those, cumulatively. When the body carries no parseable
    field list, fall back to the conservative cumulative order below so
    a repair is still *meaningfully different* from the last attempt.
    """
    named = _unsupported_params_from_body(error_body or b"")
    if provider_is_openai_compatible():
        max_steps = max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
        fallback: List[str] = [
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
    body: Optional[bytes], fields: tuple[str, ...]
) -> Optional[bytes]:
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
def _classify_sse_frame(frame: bytes) -> Optional[dict]:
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
# mid-stream error frame in both ``event_generator`` and
# ``frame_generator``.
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


class ProxyCore:
    def __init__(self, pool: KeyPool, provider: str = "openrouter") -> None:
        self.pool = pool
        self.provider = provider
        self.client: Optional[httpx.AsyncClient] = None
        self._prewarm_task: Optional[asyncio.Task] = None
        self._health_task: Optional[asyncio.Task] = None
        # Cap concurrent streams so we stay under Nvidia free-worker limit (~32)
        self._free_sem = asyncio.Semaphore(FREE_MODEL_MAX_CONCURRENT)

    async def start(self) -> None:
        limits = httpx.Limits(
            max_connections=MAX_CONNECTIONS,
            max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=KEEPALIVE_EXPIRY,
        )
        timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT,
            read=READ_TIMEOUT,
            write=WRITE_TIMEOUT,
            pool=POOL_TIMEOUT,
        )
        self.client = httpx.AsyncClient(
            http2=True,
            limits=limits,
            timeout=timeout,
            headers={
                "HTTP-Referer": UPSTREAM_REFERER,
                "X-Title": UPSTREAM_TITLE,
            },
            follow_redirects=True,
        )
        # Pre-warming is strictly background work. Never delay proxy readiness
        # or the first real request waiting for an upstream connection.
        self._prewarm_task = asyncio.create_task(self._prewarm_loop())
        self._health_task = asyncio.create_task(self._health_loop())

    async def stop(self) -> None:
        for task in (self._prewarm_task, self._health_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.client:
            await self.client.aclose()
            self.client = None

    async def _prewarm(self) -> None:
        if self.pool.total == 0:
            log.warning("Skipping TLS prewarm - no keys available yet")
            return

        assert self.client is not None
        key, _, _ = self.pool.next_key()
        models_url = get_models_url()
        try:
            resp = await self.client.get(
                models_url,
                headers={"Authorization": f"Bearer {key}"},
                timeout=10.0,
            )
            await resp.aread()
            log.info("TLS pre-warm complete (status=%s)", resp.status_code)
        except Exception as e:
            log.warning("Pre-warm failed (non-fatal): %s", e)

    async def _prewarm_loop(self) -> None:
        # Let the proxy become ready and accept real traffic first.
        # Pre-warming must never race the first production request.
        await asyncio.sleep(2.0)
        while True:
            await self._prewarm()
            await asyncio.sleep(PREWARM_INTERVAL)

    async def _health_loop(self) -> None:
        """Periodically log key-pool health; recovery is lazy inside next_key."""
        while True:
            await asyncio.sleep(HEALTH_CHECK_INTERVAL)
            s = self.pool.stats()
            pl.keys_health(s)  # logging-only rendering
            log.info(
                "Key health: total=%d healthy=%d cooling=%d suspended=%d in_flight=%d",
                s["total"],
                s["healthy"],
                s["cooling"],
                s["suspended"],
                s.get("in_flight", 0),
            )

    def _headers(
        self, key: str, extra: Optional[Dict[str, str]] = None
    ) -> Dict[str, str]:
        h = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": UPSTREAM_REFERER,
            "X-Title": UPSTREAM_TITLE,
        }
        if extra:
            h.update(extra)
        return h

    async def _probe_empty_openai_stream(
        self,
        upstream: Any,
        key_idx: int,
        request_id: str,
    ) -> Any:
        """Pre-flight probe for OpenAI passthrough streams.

        Reads ahead (bounded) until the first content-bearing frame or
        EOF/[DONE]. If the upstream 200 yields no text/reasoning/tool
        output at all, marks the key, releases the upstream, and returns
        a plain 502 Response flagged ``_atlas_empty_stream`` so
        ``forward()`` can retry on the next key — mirroring the
        non-streaming empty-200 policy. Any other outcome returns an
        iterator that replays the probed prefix verbatim, then continues
        the live stream, so clients see identical bytes (just the first
        chunk marginally later).

        Anthropic ``/messages`` streams never come through here: their
        empty-stream handling (error event + synthesized stop) is
        unchanged, as is ``iter_upstream_sse`` (translation path).
        """
        probe_deadline = time.monotonic() + float(STREAM_FIRST_BYTE_TIMEOUT or 30.0)
        buffered: list[bytes] = []
        saw_content = False
        saw_done = False
        prompt_fault: Optional[dict] = None
        raw_iter = upstream.aiter_raw()

        async def _replay_then_live() -> AsyncIterator[bytes]:
            for chunk in buffered:
                yield chunk
            async for chunk in raw_iter:
                yield chunk

        try:
            while True:
                remaining = probe_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(
                        raw_iter.__anext__(), timeout=remaining
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    break
                if not raw:
                    continue
                buffered.append(raw)
                # Classify per complete SSE frame so a content chunk
                # split across reads is still recognised; the trailing
                # partial frame (if any) is classified whole below.
                joined = b"".join(buffered)
                frames = joined.split(b"\n\n")
                for frame in frames[:-1]:
                    ferr = _classify_sse_frame(frame)
                    if ferr is not None and ferr["kind"] in _NON_RETRYABLE_PROMPT_KINDS:
                        prompt_fault = ferr
                    elif is_openai_done_frame(frame):
                        saw_done = True
                    elif _is_content_sse_frame(frame):
                        saw_content = True
                tail = frames[-1]
                if tail.strip():
                    terr = _classify_sse_frame(tail)
                    if terr is not None and terr["kind"] in _NON_RETRYABLE_PROMPT_KINDS:
                        prompt_fault = terr
                if tail.strip() and _is_content_sse_frame(tail):
                    saw_content = True
                if saw_done and _is_content_sse_frame(tail):
                    saw_content = True
                if prompt_fault is not None:
                    break
                if saw_content or saw_done:
                    # Need every frame up to [DONE] before deciding the
                    # turn was empty; content already proves non-empty.
                    if saw_content:
                        break
                    # saw_done without content: loop will hit EOF next
                    # read (or deadline) — keep draining so a trailing
                    # content frame after [DONE] is not missed.
                    continue
        except asyncio.CancelledError:
            raise
        except (httpx.ReadError, httpx.StreamError):
            # Fall through to the normal generator, which classifies and
            # handles the read error exactly as before.
            pass
        if prompt_fault is not None:
            # Deterministic prompt rejection (e.g. upstream content-policy
            # filter): same body will fail on every key. Fail fast as a
            # 400 request fault, do NOT penalise the healthy key, and flag
            # it so forward() returns immediately without key retries.
            log.warning(
                "req=%s key_idx=%d upstream filtered prompt kind=%s type=%s: %s",
                request_id, key_idx, prompt_fault["kind"],
                prompt_fault.get("raw_type"), prompt_fault.get("message", "")[:300],
            )
            try:
                await upstream.aclose()
            except Exception:
                pass
            await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
            await _quiet_cleanup(
                self._free_sem.release, what="free_sem.release", rid=request_id
            )
            resp = JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": (
                            "Upstream filtered this prompt under its content policy"
                            if prompt_fault["kind"] == "content_filtered"
                            else "Upstream rejected this prompt (context length)"
                        ),
                        "type": "invalid_request_error",
                        "code": 400,
                    }
                },
                headers={"x-request-id": request_id},
            )
            resp._atlas_prompt_fault = True  # type: ignore[attr-defined]
            return resp
        if saw_content:
            return _replay_then_live()
        # Empty turn: nothing usable was produced. Discard, penalise the
        # key (502, same as non-streaming empty), signal retry upstream.
        log.warning(
            "req=%s key_idx=%d status=200 empty-content stream "
            "(no text/reasoning/tool output before EOF)",
            request_id, key_idx,
        )
        try:
            await self.pool.mark_error(key_idx, 502)
        except Exception:
            pass
        try:
            await upstream.aclose()
        except Exception:
            pass
        await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
        await _quiet_cleanup(
            self._free_sem.release, what="free_sem.release", rid=request_id
        )
        resp = JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": "Upstream returned an empty response; retry the turn",
                    "type": "proxy_error",
                    "code": 502,
                }
            },
            headers={"x-request-id": request_id},
        )
        resp._atlas_empty_stream = True  # type: ignore[attr-defined]
        return resp

    async def forward(
        self,
        method: str,
        url: str,
        body: Optional[bytes] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        stream: bool = False,
        request_id: str = "",
    ) -> Response | StreamingResponse:
        assert self.client is not None
        last_error: Optional[Exception] = None
        last_status = 502

        # Single authoritative point that overrides any client-supplied model
        # with the active provider's hardcoded default.
        body = _enforce_default_model(body)

        for attempt in range(MAX_RETRIES + 1):
            key, key_idx, is_healthy = self.pool.next_key()
            # Fast-fail when all keys are cooling/suspended — no point burning
            # MAX_RETRIES attempts against keys that will almost certainly fail.
            if not is_healthy and attempt == 0:
                s = self.pool.stats()
                log.warning(
                    "req=%s all keys unhealthy (healthy=%d cooling=%d suspended=%d) — fast-failing with 503",
                    request_id, s["healthy"], s["cooling"], s["suspended"],
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": "All upstream API keys are temporarily unavailable (cooldown/suspended). Try again shortly.",
                            "type": "proxy_error",
                            "code": 503,
                        }
                    },
                    headers={"x-request-id": request_id},
                )
            headers = self._headers(key, extra_headers)
            t0 = time.perf_counter()
            try:
                if stream:
                    result = await self._stream_forward(
                        method, url, headers, body, key_idx, request_id, t0,
                    )
                    if isinstance(result, StreamingResponse):
                        return result
                    # Deterministic prompt fault (content-policy filter /
                    # context length): fail fast, no key retry, no 400-repair
                    # resend — the same body will always be rejected.
                    if getattr(result, "_atlas_prompt_fault", False):
                        result.headers["x-request-id"] = request_id
                        return result
                    # Empty streamed turn (200, no content/reasoning/tools):
                    # _stream_forward signals it as a plain 502 Response
                    # before any client bytes, so retry on the next key —
                    # bounded by EMPTY_RESPONSE_MAX_RETRIES, mirroring the
                    # non-streaming empty-200 policy. Other pre-stream
                    # failures keep their existing handling below.
                    if (
                        result.status_code == 502
                        and getattr(result, "_atlas_empty_stream", False)
                    ):
                        # Budget is EMPTY_RESPONSE_MAX_RETRIES only — do not
                        # fall through to the RETRY_STATUSES/MAX_RETRIES
                        # path below, or empty turns would burn up to
                        # MAX_RETRIES upstream calls per client turn.
                        _empty_budget = max(0, int(EMPTY_RESPONSE_MAX_RETRIES))
                        if attempt < _empty_budget:
                            log.warning(
                                "req=%s key_idx=%d stream empty-content attempt=%d — retrying on next key",
                                request_id, key_idx, attempt + 1,
                            )
                            try:
                                pl.trace(request_id).retry(attempt + 1, "empty stream")
                            except Exception:
                                pass
                            last_status = 502
                            continue
                        log.warning(
                            "req=%s key_idx=%d stream empty-content "
                            "(retries exhausted) — returning 502",
                            request_id, key_idx,
                        )
                        result.headers["x-request-id"] = request_id
                        return result
                    # --- 400 repair-and-retry for streaming (pre-stream 400) ---
                    if result.status_code == 400:
                        _err_body = result.body if isinstance(result, Response) and hasattr(result, "body") else b""
                        repair_fields_all = _repair_fields_for_status(body, _err_body)
                        max_attempts = (
                            max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
                            if provider_is_openai_compatible()
                            else _400_REPAIR_MAX_ATTEMPTS
                        )
                        for repair_step in range(1, max_attempts):
                            repair_fields = tuple(repair_fields_all[:repair_step])
                            repaired_body = _strip_body_fields(body, repair_fields)
                            if repaired_body is None:
                                continue
                            # Never resend an identical payload.
                            if repaired_body == body:
                                break
                            log.warning(
                                "req=%s attempt=%d/%d upstream HTTP 400 (stream) — "
                                "retrying without %s",
                                request_id,
                                repair_step + 1,
                                _400_REPAIR_MAX_ATTEMPTS,
                                ", ".join(repair_fields),
                            )
                            try:
                                pl.trace(request_id).retry(repair_step + 1, f"400 repair: drop {', '.join(repair_fields)}")
                            except Exception:
                                pass
                            key_r, key_idx_r, _ = self.pool.next_key()
                            headers_r = self._headers(key_r, extra_headers)
                            result_r = await self._stream_forward(
                                method, url, headers_r, repaired_body,
                                key_idx_r, request_id, t0,
                            )
                            if isinstance(result_r, StreamingResponse):
                                return result_r
                            result = result_r
                            if result_r.status_code != 400:
                                break
                    # Streaming upstream failures normally retry only for
                    # RETRY_STATUSES.
                    if result.status_code in RETRY_STATUSES and attempt < MAX_RETRIES:
                        log.warning(
                            "req=%s key_idx=%d stream-status=%d attempt=%d — retrying with next key",
                            request_id,
                            key_idx,
                            result.status_code,
                            attempt + 1,
                        )
                        try:
                            pl.trace(request_id).retry(attempt + 1, f"stream status={result.status_code}")
                        except Exception:
                            pass
                        last_status = result.status_code
                        continue
                    # Last repair attempt consumed — return the
                    # final 400 verbatim (status from _stream_forward)
                    # without penalising the key further.
                    log.warning(
                        "req=%s key_idx=%d status=400 validation failure — "
                        "key not penalised (request fault)",
                        request_id, key_idx,
                    )
                    result.headers["x-request-id"] = request_id
                    return result

                await self.pool.acquire(key_idx)
                pl.trace(request_id).sent(key_idx)  # logging-only lifecycle trace
                try:
                    resp = await self.client.request(
                        method, url, headers=headers, content=body
                    )
                    latency_ms = (time.perf_counter() - t0) * 1000
                    status = resp.status_code

                    if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                        await self.pool.mark_error(key_idx, status)
                        log.warning(
                            "req=%s key_idx=%d status=%d attempt=%d — retrying",
                            request_id,
                            key_idx,
                            status,
                            attempt + 1,
                        )
                        try:
                            pl.trace(request_id).retry(attempt + 1, f"status={status}")
                        except Exception:
                            pass
                        last_status = status
                        continue

                    # --- 400 repair-and-retry: only after upstream HTTP 400,
                    #     only on attempt 1 (the body was already sent untouched).
                    #     Repairs operate on a separate copy of the payload.
                    if status == 400 and attempt == 0:
                        repair_fields_all = _repair_fields_for_status(body, resp.content)
                        max_attempts = (
                            max(1, int(NVIDIA_MAX_REPAIR_ATTEMPTS))
                            if provider_is_openai_compatible()
                            else _400_REPAIR_MAX_ATTEMPTS
                        )
                        for repair_step in range(1, max_attempts):
                            repair_fields = tuple(repair_fields_all[:repair_step])
                            repaired_body = _strip_body_fields(body, repair_fields)
                            if repaired_body is None:
                                continue  # identical payload -> do not resend
                            if repaired_body == body:
                                break
                            log.warning(
                                "req=%s attempt=%d/%d upstream HTTP 400 — "
                                "retrying without %s",
                                request_id,
                                repair_step + 1,
                                _400_REPAIR_MAX_ATTEMPTS,
                                ", ".join(repair_fields),
                            )
                            try:
                                pl.trace(request_id).retry(repair_step + 1, f"400 repair: drop {', '.join(repair_fields)}")
                            except Exception:
                                pass
                            key_r, key_idx_r, _ = self.pool.next_key()
                            headers_r = self._headers(key_r, extra_headers)
                            await self.pool.acquire(key_idx_r)
                            try:
                                resp_r = await self.client.request(
                                    method, url, headers=headers_r,
                                    content=repaired_body,
                                )
                                status_r = resp_r.status_code
                                data_r = resp_r.content
                                if status_r < 400:
                                    # Repaired retry succeeded — return normally.
                                    await self.pool.mark_success(
                                        key_idx_r,
                                        (time.perf_counter() - t0) * 1000,
                                    )
                                    out_headers_r = {
                                        k: v
                                        for k, v in resp_r.headers.items()
                                        if k.lower()
                                        not in (
                                            "transfer-encoding",
                                            "content-encoding",
                                            "content-length",
                                            "connection",
                                        )
                                    }
                                    out_headers_r["x-request-id"] = request_id
                                    _tr_r = pl.trace(request_id)
                                    _tr_r.upstream(key_idx_r, status_r)
                                    try:
                                        _tr_r.observe_usage(loads(data_r))
                                    except Exception:
                                        pass
                                    _tr_r.finish(status=status_r)
                                    log.info(
                                        "req=%s key_idx=%d status=%d "
                                        "latency=%.0fms bytes=%d (400-repair)",
                                        request_id,
                                        key_idx_r,
                                        status_r,
                                        (time.perf_counter() - t0) * 1000,
                                        len(data_r),
                                    )
                                    if MAX_RESPONSE_BYTES > 0 and len(data_r) > MAX_RESPONSE_BYTES:
                                        await self.pool.mark_error(key_idx_r, 413)
                                        log.warning(
                                            "req=%s response too large (%d > %d bytes) — returning 413 (400-repair)",
                                            request_id, len(data_r), MAX_RESPONSE_BYTES,
                                        )
                                        return JSONResponse(
                                            status_code=413,
                                            content={
                                                "error": {
                                                    "message": (
                                                        f"Response exceeded max size of "
                                                        f"{MAX_RESPONSE_BYTES} bytes "
                                                        f"(was {len(data_r)} bytes). "
                                                        f"Use stream=True for large responses."
                                                    ),
                                                    "type": "length",
                                                }
                                            },
                                            headers={"x-request-id": request_id},
                                        )
                                    return Response(
                                        content=data_r,
                                        status_code=status_r,
                                        headers=out_headers_r,
                                        media_type=resp_r.headers.get(
                                            "content-type"
                                        ),
                                    )
                                # Still failing — record and try next repair step.
                                await self.pool.mark_error(key_idx_r, status_r)
                                status = status_r
                                data = data_r
                                resp = resp_r
                            finally:
                                await self.pool.release(key_idx_r)

                    if status >= 400:
                        # 400/404/422 are request faults, not key faults —
                        # KeyPool.mark_error now no-ops for them, but skip
                        # the call entirely so logs stay honest. 403 is
                        # body-classified: only genuine auth failures
                        # (_classify_403 == "auth") count against the key;
                        # permission/gate 403s fail the request without
                        # penalising the key.
                        if status == 403:
                            _cls = _classify_403(resp.content)
                            if _cls in ("auth", "auth-exact"):
                                await self.pool.mark_error(key_idx, status, count=_cls)
                            else:
                                log.warning(
                                    "req=%s key_idx=%d status=403 class=%s — "
                                    "key not penalised (permission/gate, not auth)",
                                    request_id, key_idx, _cls,
                                )
                        elif status not in (400, 404, 422):
                            await self.pool.mark_error(key_idx, status)
                    else:
                        # Empty 200 (no usable content) is a failed turn,
                        # not a success: retry on the next key a bounded
                        # number of times, then fail loudly with 502.
                        _empty = _is_empty_response_body(resp.content)
                        if _empty and attempt < max(0, int(EMPTY_RESPONSE_MAX_RETRIES)):
                            log.warning(
                                "req=%s key_idx=%d status=200 empty-content "
                                "attempt=%d — retrying on next key",
                                request_id, key_idx, attempt + 1,
                            )
                            try:
                                pl.trace(request_id).retry(attempt + 1, "empty 200")
                            except Exception:
                                pass
                            await self.pool.mark_error(key_idx, 502)
                            last_status = 502
                            continue
                        if _empty:
                            log.warning(
                                "req=%s key_idx=%d status=200 empty-content "
                                "(retries exhausted) — returning 502",
                                request_id, key_idx,
                            )
                            await self.pool.mark_error(key_idx, 502)
                            return JSONResponse(
                                status_code=502,
                                content={
                                    "error": {
                                        "message": "Upstream returned an empty response; retry the turn",
                                        "type": "proxy_error",
                                        "code": 502,
                                    }
                                },
                                headers={"x-request-id": request_id},
                            )
                        await self.pool.mark_success(key_idx, latency_ms)

                    out_headers = {
                        k: v
                        for k, v in resp.headers.items()
                        if k.lower()
                        not in (
                            "transfer-encoding",
                            "content-encoding",
                            "content-length",
                            "connection",
                        )
                    }
                    out_headers["x-request-id"] = request_id
                    data = resp.content
                    _tr = pl.trace(request_id)
                    _tr.upstream(key_idx, status)  # logging-only lifecycle trace
                    try:
                        _tr.observe_usage(loads(data))
                    except Exception:
                        pass
                    _tr.finish(status=status)
                    log.info(
                        "req=%s key_idx=%d status=%d latency=%.0fms bytes=%d",
                        request_id,
                        key_idx,
                        status,
                        latency_ms,
                        len(data),
                    )
                    # Enforce response-size cap to bound memory under load
                    if MAX_RESPONSE_BYTES > 0 and len(data) > MAX_RESPONSE_BYTES:
                        await self.pool.mark_error(key_idx, 413)
                        log.warning(
                            "req=%s response too large (%d > %d bytes) — returning 413",
                            request_id, len(data), MAX_RESPONSE_BYTES,
                        )
                        return JSONResponse(
                            status_code=413,
                            content={
                                "error": {
                                    "message": (
                                        f"Response exceeded max size of "
                                        f"{MAX_RESPONSE_BYTES} bytes "
                                        f"(was {len(data)} bytes). "
                                        f"Use stream=True for large responses."
                                    ),
                                    "type": "length",
                                }
                            },
                            headers={"x-request-id": request_id},
                        )
                    return Response(
                        content=data,
                        status_code=status,
                        headers=out_headers,
                        media_type=resp.headers.get("content-type"),
                    )
                finally:
                    await self.pool.release(key_idx)

            except (httpx.TimeoutException, httpx.TransportError) as e:
                await self.pool.mark_error(key_idx, 599)
                last_error = e
                last_status = (
                    504 if isinstance(e, httpx.TimeoutException) else 502
                )
                log.warning(
                    "req=%s key_idx=%d transport error attempt=%d: %s",
                    request_id,
                    key_idx,
                    attempt + 1,
                    e,
                )
                if attempt >= MAX_RETRIES:
                    break
                continue

        msg = f"proxy upstream error after retries: {last_error}"
        log.error("req=%s %s", request_id, msg)
        return JSONResponse(
            status_code=last_status,
            content={
                "error": {
                    "message": msg,
                    "type": "proxy_error",
                    "code": last_status,
                }
            },
            headers={"x-request-id": request_id},
        )

    async def _open_upstream_stream(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        key_idx: int,
        request_id: str,
    ) -> Tuple[Any, int, float] | Response:
        """
        Shared upstream-connection logic for streaming forward paths.

        Acquires the free-model semaphore and pool in-flight slot, builds and
        sends the request, checks the status code.  Returns either:
          - (upstream_response, key_idx, t0) on success (caller must handle
            cleanup in its own finally block: aclose upstream, release key_idx,
            release _free_sem, mark_success/error)
          - Response(...) on connection failure or non-retryable/transient status
            (in this case the caller must NOT do cleanup — this method already
            released everything and returned a terminal Response.)

        This eliminates the duplicated connection + status-check + mark_error
        code between _stream_forward (proxy.py) and translate_stream (routes.py).
        """
        assert self.client is not None
        t0 = time.perf_counter()
        await self._free_sem.acquire()
        await self.pool.acquire(key_idx)
        # Authoritative model override at the boundary to upstream.
        body = _enforce_default_model(body)
        req = self.client.build_request(method, url, headers=headers, content=body)
        try:
            upstream = await self.client.send(req, stream=True)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            await self.pool.mark_error(key_idx, 599)
            await self.pool.release(key_idx)
            self._free_sem.release()
            log.warning(
                "req=%s key_idx=%d stream connect error: %s",
                request_id, key_idx, e,
            )
            return Response(
                content=dumps({
                    "error": {
                        "message": f"upstream connect error: {e}",
                        "type": "proxy_error",
                    }
                }),
                status_code=502,
                media_type="application/json",
            )

        status = upstream.status_code
        if status in RETRY_STATUSES or status >= 400:
            pl.trace(request_id).upstream(key_idx, status)  # logging-only
            # Log the rejected status explicitly. Without this line a
            # pre-stream upstream rejection (400, 404, ...) produced
            # only the "▶ <rid> ... STREAM" start line and no status
            # line at all, so the failure was invisible in the logs.
            log.warning(
                "req=%s key_idx=%d upstream rejected status=%d stream=1",
                request_id, key_idx, status,
            )
            data = await upstream.aread()
            # Classification/marking must never leak the semaphore, the
            # pool slot, or the upstream connection: guarantee cleanup
            # in finally even if classification raises unexpectedly.
            try:
                if status == 403:
                    _cls = _classify_403(data)
                    if _cls in ("auth", "auth-exact"):
                        await self.pool.mark_error(key_idx, status, count=_cls)
                    else:
                        log.warning(
                            "req=%s key_idx=%d status=403 class=permission — "
                            "key not penalised",
                            request_id, key_idx,
                        )
                elif status not in (400, 404, 422):
                    if not (
                        self.provider == "openrouter"
                        and _is_agentic_harness_gate(status, data)
                    ):
                        await self.pool.mark_error(key_idx, status)
            except Exception:
                log.warning(
                    "req=%s key_idx=%d status=%d classification/marking "
                    "failed — continuing to cleanup",
                    request_id, key_idx, status, exc_info=True,
                )
            try:
                error_text = data.decode("utf-8", errors="replace")
                try:
                    error_json = _json.loads(error_text)
                    if isinstance(error_json, dict):
                        for field in (
                            "api_key", "apiKey", "key", "token",
                            "access_token", "authorization",
                        ):
                            if field in error_json:
                                error_json[field] = "[REDACTED]"
                        error_text = _json.dumps(error_json, ensure_ascii=False)
                except (ValueError, TypeError):
                    pass
                log.warning(
                    "req=%s upstream_error_body status=%d body=%s",
                    request_id, status, error_text[:1000],
                )
            except Exception as e:
                log.debug(
                    "req=%s could not log upstream error body: %s",
                    request_id, e,
                )
            await upstream.aclose()
            await self.pool.release(key_idx)
            self._free_sem.release()
            return Response(
                content=data,
                status_code=upstream.status_code,
                media_type=upstream.headers.get(
                    "content-type", "application/json"
                ),
            )
        log.info(
            "req=%s key_idx=%d status=%d stream=1",
            request_id, key_idx, status,
        )
        pl.trace(request_id).upstream(key_idx, status)  # logging-only lifecycle trace
        return upstream, key_idx, t0

    async def _stream_forward(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        key_idx: int,
        request_id: str,
        t0: float,
    ) -> StreamingResponse | Response:
        """
        Open upstream SSE. Retry is handled by forward() only when we return
        a plain Response (failure before any client bytes). Once we return
        StreamingResponse, chunks are flushed immediately and sanitized —
        except OpenAI passthrough, which briefly buffers pre-content
        frames so an empty 200 can still be retried (see below).
        """
        result = await self._open_upstream_stream(
            method, url, headers, body, key_idx, request_id
        )
        if isinstance(result, Response):
            return result
        upstream, key_idx, t0 = result
        probed_iter = None
        is_messages_url = "/messages" in url
        if not is_messages_url:
            probed = await self._probe_empty_openai_stream(
                upstream, key_idx, request_id
            )
            if isinstance(probed, Response):
                return probed
            probed_iter = probed

        out_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower()
            not in (
                "transfer-encoding",
                "content-encoding",
                "content-length",
                "connection",
            )
        }
        out_headers["content-type"] = "text/event-stream; charset=utf-8"
        out_headers["cache-control"] = "no-cache, no-transform"
        out_headers["x-accel-buffering"] = "no"
        out_headers["connection"] = "keep-alive"
        out_headers["x-request-id"] = request_id

        async def event_generator() -> AsyncIterator[bytes]:
            """
            Pass-through SSE with:
              • drop OpenAI-style data: [DONE] trailers
              • detect mid-stream provider errors (rate limit / concurrent / idle)
              • emit SSE keepalives so clients/middleboxes do not idle-out
              • Anthropic: synthesize message_stop ONLY on clean early close
                that already produced content (never on provider overload)
              • track whether any bytes were yielded
              • always release the key's in-flight slot + free-model semaphore
            """

            buf = b""
            saw_message_stop = False
            stream_error = False
            stream_error_reason = ""  # diagnostic: who caused the stream to fail
            saw_content = False
            yielded_any = False
            error_emitted = False
            is_messages = "/messages" in url
            done_seen = False
            first_content_at = None
            last_content_at = time.monotonic()
            stream_started_at = time.monotonic()
            try:
                keepalive_interval = float(PROXY_KEEPALIVE_SECONDS) if PROXY_KEEPALIVE_SECONDS else 15.0
            except NameError:
                keepalive_interval = 15.0

            try:
                aiter = probed_iter if probed_iter is not None else upstream.aiter_raw()
                while True:
                    try:
                        raw = await asyncio.wait_for(aiter.__anext__(), timeout=keepalive_interval)
                    except asyncio.TimeoutError:
                        # Distinguish "no upstream response" (never
                        # connected / no bytes) from "connected but no
                        # content yet" (headers or keepalives only) and
                        # from a mid-stream stall. Keepalives alone must
                        # not satisfy the first-content deadline: a
                        # reasoning model may take seconds to think, but
                        # it must eventually emit content or fail.
                        now = time.monotonic()
                        fb = float(STREAM_FIRST_BYTE_TIMEOUT or 0)
                        idle = float(STREAM_IDLE_TIMEOUT or 0)
                        if first_content_at is None and fb > 0 and (now - stream_started_at) > fb:
                            stream_error = True
                            stream_error_reason = "first_byte_timeout"
                            log.warning(
                                "req=%s key_idx=%d stream first-content timeout "
                                "after %.0fs (no content frame)",
                                request_id, key_idx, fb,
                            )
                            try:
                                await self.pool.mark_error(key_idx, 504)
                            except Exception:
                                pass
                            break
                        if first_content_at is not None and idle > 0 and (now - last_content_at) > idle:
                            stream_error = True
                            stream_error_reason = "idle_timeout"
                            log.warning(
                                "req=%s key_idx=%d stream idle timeout after %.0fs",
                                request_id, key_idx, idle,
                            )
                            try:
                                await self.pool.mark_error(key_idx, 504)
                            except Exception:
                                pass
                            break
                        # No data from upstream → emit client keepalive and keep waiting
                        if not stream_error:
                            yield b": keepalive\n\n"
                            yielded_any = True
                        continue
                    except StopAsyncIteration:
                        break

                    if not raw:
                        continue
                    buf += raw

                    while True:
                        sep = buf.find(b"\n\n")
                        crlf = False
                        if sep < 0:
                            sep = buf.find(b"\r\n\r\n")
                            if sep < 0:
                                break
                            crlf = True
                        frame = buf[:sep]
                        buf = buf[sep + (4 if crlf else 2):]

                        if is_openai_done_frame(frame):
                            done_seen = True
                            # Preserve [DONE] for OpenAI clients. It was
                            # previously dropped for everyone, which
                            # breaks strict OpenAI SSE consumers that
                            # wait for the sentinel. Anthropic clients
                            # still never see it.
                            if not is_messages:
                                yield b"data: [DONE]\n\n"
                                yielded_any = True
                            continue

                        frame_error = _classify_sse_frame(frame)
                        if frame_error is not None:
                            stream_error = True
                            stream_error_reason = f"provider_error/{frame_error['kind']}"
                            log.warning(
                                "req=%s key_idx=%d mid-stream provider error kind=%s type=%s: %s",
                                request_id,
                                key_idx,
                                frame_error["kind"],
                                frame_error.get("raw_type"),
                                frame[:300],
                            )
                            # Map the *structured* error kind to a status.
                            # Never collapse everything to 429: context-length
                            # errors are not rate limits, and overload/idle
                            # are distinct upstream conditions.
                            err_status = _KIND_TO_STATUS.get(frame_error["kind"], 502)
                            # Prompt faults (content_filtered/context_length)
                            # are deterministic for this body: do not penalise
                            # a healthy key and do not suggest client retries.
                            _prompt_fault = frame_error["kind"] in _NON_RETRYABLE_PROMPT_KINDS
                            if not _prompt_fault:
                                try:
                                    await self.pool.mark_error(key_idx, err_status)
                                except Exception:
                                    pass
                            # Surface a normalized error to the downstream
                            # translator/client. Never turn a failed stream into
                            # a normal successful completion.
                            message = (
                                "Upstream filtered this prompt under its content policy"
                                if frame_error["kind"] == "content_filtered"
                                else "Upstream provider stream failed; retry the turn"
                            )
                            if is_messages:
                                error_frame = (
                                    b'event: error\n'
                                    b'data: {"type":"error","error":'
                                    + _json.dumps({
                                        "type": "invalid_request_error" if _prompt_fault else "api_error",
                                        "message": message,
                                    }).encode()
                                    + b'}\n\n'
                                )
                            else:
                                error_frame = (
                                    b'data: {"error":'
                                    + _json.dumps({
                                        "message": message,
                                        "type": "invalid_request_error" if _prompt_fault else "upstream_error",
                                        "code": 400 if _prompt_fault else 502,
                                    }).encode()
                                    + b'}\n\n'
                                )
                            yield error_frame
                            error_emitted = True
                            yielded_any = True
                            return

                        if is_messages and b"message_stop" in frame:
                            saw_message_stop = True
                        if _is_content_sse_frame(frame):
                            saw_content = True
                            if first_content_at is None:
                                first_content_at = time.monotonic()
                            last_content_at = time.monotonic()
                        try:
                            pl.observe_sse_frame(frame, pl.trace(request_id))
                        except Exception:
                            pass
                        yield frame + b"\n\n"
                        yielded_any = True

                if buf.strip() and not is_openai_done_frame(buf):
                    if _is_content_sse_frame(buf):
                        saw_content = True
                        if first_content_at is None:
                            first_content_at = time.monotonic()
                        last_content_at = time.monotonic()
                    if is_messages and b"message_stop" in buf:
                        saw_message_stop = True
                    try:
                        pl.observe_sse_frame(buf, pl.trace(request_id))
                    except Exception:
                        pass
                    yield buf if buf.endswith(b"\n\n") else buf + b"\n\n"
                    yielded_any = True

                # Clean-EOF classification. A stream that ends with no
                # content at all (HTTP 200, immediate EOF, no finish)
                # — or content but no finish/[DONE]/message_stop —
                # is a failed turn, not a success. Surface an explicit
                # error instead of silently closing as if complete.
                if not stream_error and not saw_content:
                    stream_error = True
                    stream_error_reason = "empty_stream"
                    log.warning(
                        "req=%s key_idx=%d stream ended with no content "
                        "(empty_stream, done_seen=%s)",
                        request_id, key_idx, done_seen,
                    )
                    try:
                        await self.pool.mark_error(key_idx, 502)
                    except Exception:
                        pass
                    if is_messages:
                        yield (
                            b"event: error\n"
                            b'data: {"type":"error","error":{"type":"api_error",'
                            b'"message":"Upstream produced no output; retry the turn"}}\n\n'
                        )
                        error_emitted = True
                    else:
                        yield (
                            b'data: {"error":{"type":"upstream_error",'
                            b'"message":"Upstream produced no output; retry the turn"}}\n\n'
                        )
                        error_emitted = True
                    yielded_any = True
                elif (
                    not stream_error
                    and saw_content
                    and not is_messages
                    and not done_seen
                ):
                    # OpenAI stream with content but no finish/[DONE]:
                    # premature termination. Warn (do not fabricate a
                    # finish_reason) so the client sees truncation.
                    stream_error = True
                    stream_error_reason = "premature_eof"
                    log.warning(
                        "req=%s key_idx=%d stream ended without finish "
                        "(premature_eof, content seen)",
                        request_id, key_idx,
                    )
                    try:
                        await self.pool.mark_error(key_idx, 502)
                    except Exception:
                        pass
                    if not error_emitted:
                        yield (
                            b'data: {"error":{"type":"upstream_error",'
                            b'"message":"Upstream stream ended before completion; retry the turn"}}\n\n'
                        )
                        error_emitted = True

            except (httpx.ReadError, httpx.StreamError) as e:
                stream_error = True
                stream_error_reason = f"upstream_closed/{type(e).__name__}: {e}"
                log.warning(
                    "req=%s key_idx=%d stream upstream closed early: %s (saw_message_stop=%s yielded=%s)",
                    request_id,
                    key_idx,
                    e,
                    saw_message_stop,
                    yielded_any,
                )
                try:
                    await self.pool.mark_error(key_idx, 599)
                except Exception:
                    pass
            except asyncio.CancelledError:
                stream_error = True
                stream_error_reason = "client_cancelled"
                log.info("req=%s stream cancelled by client", request_id)
                raise
            except Exception as e:
                stream_error = True
                stream_error_reason = f"mid_stream_error/{type(e).__name__}: {e}"
                log.warning("req=%s stream mid-body error: %s", request_id, e)
                try:
                    await self.pool.mark_error(key_idx, 500)
                except Exception:
                    pass
            finally:
                # For is_messages (Anthropic-format) streams, always terminate
                # with a clean message_stop if we haven't already. This applies
                # to both the "incomplete upstream" case (saw_content but no
                # message_stop) AND mid-stream error cases (stream_error=True)
                # so the Anthropic SDK doesn't hang in "Thought for…" waiting
                # for a stop frame after a provider_error (e.g. 402 Insufficient
                # balance) cuts the stream short.
                if (
                    is_messages
                    and saw_content
                    and not saw_message_stop
                    and not stream_error
                ):
                    log.warning(
                        "req=%s synthesizing message_stop after incomplete upstream (stream_error=%s reason=%s)",
                        request_id,
                        stream_error,
                        stream_error_reason,
                    )
                    tail = (
                        b'event: message_delta\n'
                        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                        b'"usage":{"output_tokens":0}}\n\n'
                        b'event: message_stop\n'
                        b'data: {"type":"message_stop"}\n\n'
                    )
                    try:
                        yield tail
                    except Exception:
                        pass
                elif is_messages and not saw_message_stop and stream_error:
                    if not error_emitted and stream_error_reason != "client_cancelled":
                        err = (
                            b'event: error\n'
                            b'data: {"type":"error","error":{"type":"api_error",'
                            b'"message":"Upstream stream failed; retry the turn"}}\n\n'
                        )
                        try:
                            yield err
                            error_emitted = True
                        except Exception:
                            pass

                # OpenAI-compatible streams also need an explicit failure frame.
                if (
                    not is_messages
                    and stream_error
                    and not error_emitted
                    and stream_error_reason != "client_cancelled"
                ):
                    err = (
                        b'data: {"error":{"type":"upstream_error",'
                        b'"message":"Upstream stream failed; retry the turn"}}\n\n'
                    )
                    try:
                        yield err
                        error_emitted = True
                    except Exception:
                        pass

                if not stream_error:
                    await _quiet_cleanup(
                        self.pool.mark_success,
                        key_idx, (time.perf_counter() - t0) * 1000,
                        what="mark_success", rid=request_id,
                    )

                # logging-only lifecycle completion
                _tr = pl.trace(request_id)
                if not stream_error:
                    _tr.finish(status=200)
                else:
                    _tr.fail(status=599, phase="upstream", error=f"upstream closed early / mid-stream error ({stream_error_reason})")

                await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
                await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
                await _quiet_cleanup(self._free_sem.release, what="free_sem.release", rid=request_id)

        return StreamingResponse(
            event_generator(),
            status_code=upstream.status_code,
            headers=out_headers,
            media_type="text/event-stream",
        )

    async def iter_upstream_sse(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        key_idx: int,
        request_id: str,
    ) -> AsyncIterator[bytes] | Response:
        """
        Shared upstream SSE frame iterator for translation paths.

        Handles:
        - Connection acquisition (_free_sem, pool acquire)
        - Upstream request send
        - Status code check with mark_error/release on failure
        - SSE frame iteration with keepalive emission
        - Mid-stream provider error classification via _classify_sse_frame
        - Cleanup on exit (aclose, release, semaphore release, mark_success/error)

        Returns an AsyncIterator yielding raw SSE frames (bytes) on success,
        or a Response object on connection/upstream failure (caller must return it directly).
        """
        assert self.client is not None
        t0 = time.perf_counter()
        await self._free_sem.acquire()
        await self.pool.acquire(key_idx)
        # Authoritative model override at the boundary to upstream.
        body = _enforce_default_model(body)
        req = self.client.build_request(method, url, headers=headers, content=body)
        try:
            upstream = await self.client.send(req, stream=True)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            await self.pool.mark_error(key_idx, 599)
            await self.pool.release(key_idx)
            self._free_sem.release()
            log.warning(
                "req=%s key_idx=%d stream connect error: %s",
                request_id, key_idx, e,
            )
            return Response(
                content=dumps({
                    "error": {
                        "message": f"upstream connect error: {e}",
                        "type": "proxy_error",
                    }
                }),
                status_code=502,
                media_type="application/json",
            )

        status = upstream.status_code
        if status in RETRY_STATUSES or status >= 400:
            data = await upstream.aread()
            # Same key-health policy as _open_upstream_stream: 400/404/422
            # are request faults; 403 counts only on genuine auth
            # failure. Never suspend a key for a validation error.
            # Cleanup below is guaranteed: classification/marking
            # failures must not leak the semaphore, pool slot, or
            # upstream connection.
            try:
                if status == 403:
                    _cls = _classify_403(data)
                    if _cls in ("auth", "auth-exact"):
                        await self.pool.mark_error(key_idx, status, count=_cls)
                elif status not in (400, 404, 422):
                    await self.pool.mark_error(key_idx, status)
            except Exception:
                log.warning(
                    "req=%s key_idx=%d status=%d classification/marking "
                    "failed — continuing to cleanup",
                    request_id, key_idx, status, exc_info=True,
                )
            await upstream.aclose()
            await self.pool.release(key_idx)
            self._free_sem.release()
            return Response(
                content=data,
                status_code=upstream.status_code,
                media_type=upstream.headers.get(
                    "content-type", "application/json"
                ),
            )

        log.info(
            "req=%s key_idx=%d status=%d stream=1",
            request_id, key_idx, status,
        )
        pl.trace(request_id).upstream(key_idx, status)  # logging-only lifecycle trace

        async def frame_generator() -> AsyncIterator[bytes]:
            """
            Yield raw SSE frames with keepalive and error detection.
            """

            buf = b""
            stream_error = False
            stream_error_reason = ""  # diagnostic: who caused the stream to fail
            done_seen = False
            first_content_at = None
            last_content_at = time.monotonic()
            stream_started_at = time.monotonic()
            try:
                keepalive_interval = float(PROXY_KEEPALIVE_SECONDS) if PROXY_KEEPALIVE_SECONDS else 15.0
            except NameError:
                keepalive_interval = 15.0

            try:
                aiter = upstream.aiter_raw()
                while True:
                    try:
                        raw = await asyncio.wait_for(aiter.__anext__(), timeout=keepalive_interval)
                    except asyncio.TimeoutError:
                        # No data from upstream → emit client keepalive and keep waiting
                        if not stream_error:
                            yield b": keepalive\n\n"
                        continue
                    except StopAsyncIteration:
                        break

                    if not raw:
                        continue
                    buf += raw

                    while True:
                        sep = buf.find(b"\n\n")
                        crlf = False
                        if sep < 0:
                            sep = buf.find(b"\r\n\r\n")
                            if sep < 0:
                                break
                            crlf = True
                        frame = buf[:sep]
                        buf = buf[sep + (4 if crlf else 2):]

                        if is_openai_done_frame(frame):
                            done_seen = True
                            # iter_upstream_sse feeds the Anthropic
                            # translator in routes.py, which filters
                            # [DONE] itself; forward it so both
                            # downstream shapes stay correct.
                            yield b"data: [DONE]\n\n"
                            continue

                        frame_error = _classify_sse_frame(frame)
                        if frame_error is not None:
                            stream_error = True
                            stream_error_reason = f"provider_error/{frame_error['kind']}"
                            log.warning(
                                "req=%s key_idx=%d mid-stream provider error kind=%s type=%s: %s",
                                request_id,
                                key_idx,
                                frame_error["kind"],
                                frame_error.get("raw_type"),
                                frame[:300],
                            )
                            # Map the structured error kind to a status.
                            # Prompt faults are deterministic: never penalise
                            # a healthy key for a filtered/oversized prompt.
                            err_status = _KIND_TO_STATUS.get(frame_error["kind"], 502)
                            if frame_error["kind"] not in _NON_RETRYABLE_PROMPT_KINDS:
                                try:
                                    await self.pool.mark_error(key_idx, err_status)
                                except Exception:
                                    pass
                            # Do NOT yield the error frame — terminate the stream
                            # cleanly so the next request rotates off this key via
                            # next_key()'s cooldown skip. Clients see a clean SSE
                            # EOF (Anthropic clients will need a message_stop —
                            # the finally block handles that).
                            return

                        try:
                            pl.observe_sse_frame(frame, pl.trace(request_id))
                        except Exception:
                            pass
                        yield frame + b"\n\n"

                if buf.strip() and not is_openai_done_frame(buf):
                    try:
                        pl.observe_sse_frame(buf, pl.trace(request_id))
                    except Exception:
                        pass
                    yield buf if buf.endswith(b"\n\n") else buf + b"\n\n"

            except (httpx.ReadError, httpx.StreamError) as e:
                stream_error = True
                stream_error_reason = f"upstream_closed/{type(e).__name__}: {e}"
                log.warning(
                    "req=%s key_idx=%d stream upstream closed early: %s",
                    request_id,
                    key_idx,
                    e,
                )
                try:
                    await self.pool.mark_error(key_idx, 599)
                except Exception:
                    pass
            except asyncio.CancelledError:
                stream_error = True
                stream_error_reason = "client_cancelled"
                log.info("req=%s stream cancelled by client", request_id)
                raise
            except Exception as e:
                stream_error = True
                stream_error_reason = f"mid_stream_error/{type(e).__name__}: {e}"
                log.warning("req=%s stream mid-body error: %s", request_id, e)
                try:
                    await self.pool.mark_error(key_idx, 500)
                except Exception:
                    pass
            finally:
                if not stream_error:
                    await _quiet_cleanup(
                        self.pool.mark_success,
                        key_idx, (time.perf_counter() - t0) * 1000,
                        what="mark_success", rid=request_id,
                    )

                # logging-only lifecycle completion
                _tr = pl.trace(request_id)
                if not stream_error:
                    _tr.finish(status=200)
                else:
                    _tr.fail(status=599, phase="upstream", error=f"upstream closed early / mid-stream error ({stream_error_reason})")

                await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
                await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
                await _quiet_cleanup(self._free_sem.release, what="free_sem.release", rid=request_id)

        return frame_generator()
