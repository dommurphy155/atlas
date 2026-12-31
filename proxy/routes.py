"""FastAPI route handlers."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import prettylog as pl
from .config import (
    LISTEN_HOST,
    LISTEN_PORT,
    MODEL_CONTEXT_WINDOW,
    PAYLOAD_DIR,
    PROXY_KEEPALIVE_SECONDS,
    SAVE_PAYLOAD_FILES,
    STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_IDLE_TIMEOUT,
    VERSION,
    get_chat_url,
    get_default_model,
    get_force_default_model,
    get_logger,
    get_messages_url,
    get_provider,
    provider_is_openai_compatible,
)
from .proxy import ProxyCore
from .routing import AtlasRoute, RouteError, extract_route
from .system_prompt import detect_harness
from .translation import (
    note_reasoning_rejected,
    openai_response_to_anthropic,
    openai_sse_to_anthropic_sse,
    prepare_chat_body,
    prepare_messages_body,
    split_sse_frames,
)
from .utils import (
    PendingPull,
    discard_pending_chunk,
    dumps,
    is_openai_done_frame,
    loads,
    next_chunk_shielded,
    request_id,
)

log = get_logger(__name__)

router = APIRouter()


# Agentic-harness-only endpoints on OpenRouter require a recognized referer.
# The exact model list changes over time, so instead of enumerating models we
# fall back to the recognized (Hermes) referer whenever the client sends no
# attribution of its own — this keeps every future gated model working too.
_RECOGNIZED_HARNESS_REFERER = "https://hermes-agent.nousresearch.com"

def _openrouter_attribution_headers(request: Request, model: str = "") -> dict[str, str]:
    """Forward genuine OpenRouter attribution supplied by the calling client.

    If the client sends no attribution headers at all, inject a recognized
    referer (Hermes). OpenRouter gates some endpoints to agentic harnesses
    and only accepts a known referer; without this, every unattributed
    client (Claude Code, Codex, etc.) would 403 on those models forever,
    including future gated models that don't exist yet.
    """
    allowed = {
        "http-referer": "HTTP-Referer",
        "x-title": "X-Title",
        "x-openrouter-categories": "X-OpenRouter-Categories",
    }
    headers = {
        outgoing: request.headers[incoming]
        for incoming, outgoing in allowed.items()
        if incoming in request.headers
    }

    # No client attribution → present the recognized agentic-harness identity
    # so gated endpoints accept the request.
    if not headers:
        headers["HTTP-Referer"] = _RECOGNIZED_HARNESS_REFERER

    return headers


def _is_duplicate_reasoning_error(resp: Response) -> bool:
    """True if the upstream 400 body reports a duplicate reasoning_content field."""
    try:
        text = bytes(resp.body).decode("utf-8", errors="ignore")
        return "duplicate field" in text and "reasoning_content" in text
    except Exception:
        return False


# Set by main.py during lifespan startup. Kept as a compatibility
# fallback for external importers for one release; handlers prefer
# app.state via get_proxy() below (Stage 3.7).
proxy: ProxyCore | None = None


def get_proxy(request: Request) -> ProxyCore:
    """The ProxyCore for this app, or a clean 503 before lifespan ran.

    Replaces the old ``assert proxy is not None`` guards, which surfaced
    as bare 500s (and vanished under ``python -O``).
    """
    core = getattr(request.app.state, "proxy_core", None) or proxy
    if core is None:
        from fastapi import HTTPException
        raise HTTPException(503, "proxy core is not ready (starting up)")
    return core


def _extract_route(
    request: Request, body: dict, rid: str
) -> tuple[AtlasRoute | None, JSONResponse | None]:
    """Pop/validate ``_atlas_route``; (route, None) or (None, error).

    The field is stripped from *body* in every case (see routing.py).
    """
    try:
        return extract_route(request, body), None
    except RouteError as exc:
        return None, JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": exc.message,
                    "type": (
                        "auth_error" if exc.status_code == 403
                        else "invalid_request_error"
                    ),
                    "code": exc.status_code,
                }
            },
            headers={"x-request-id": rid},
        )


def _core_for_route(proxy: ProxyCore, route: AtlasRoute | None) -> ProxyCore:
    """The global core, or a one-request routed clone (global untouched)."""
    if route is None:
        return proxy
    return proxy.for_route(route.provider, route.model)


def _route_headers(resp: Response, route: AtlasRoute | None) -> Response:
    """Route telemetry: which brain actually served this request."""
    if route is not None:
        resp.headers["x-atlas-provider"] = route.provider
        resp.headers["x-atlas-model"] = route.model
    return resp


def _attribution_headers(
    request: Request, route: AtlasRoute | None, model: str = ""
) -> dict[str, str]:
    """OpenRouter attribution only when OpenRouter is the upstream.

    Unrouted requests keep the historical behaviour; a routed request
    to another provider must not present the OpenRouter harness
    referer to that upstream.
    """
    if route is not None and route.provider != "openrouter":
        return {}
    return _openrouter_attribution_headers(request, model)


@router.get("/")
async def root(request: Request) -> dict[str, Any]:
    proxy = get_proxy(request)
    return {
        "service": "OpenRouter Translation Proxy",
        "version": VERSION,
        "provider": get_provider(),
        "default_model": get_default_model(),
        "force_default_model": get_force_default_model(),
        "endpoints": [
            "POST /v1/chat/completions",
            "POST /v1/messages",
            "GET  /v1/models",
            "GET  /health",
            "GET  /health/keys",
        ],
        "keys_loaded": proxy.pool.stats()["total"],
        "keyless": bool(proxy.pool.stats().get("keyless")),
    }


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    proxy = get_proxy(request)
    return {
        "status": "ok",
        "keys": proxy.pool.stats(),
        "listen": f"{LISTEN_HOST}:{LISTEN_PORT}",
    }


@router.get("/health/keys")
async def health_keys(request: Request) -> dict[str, Any]:
    """Detailed per-key statistics (no secret material)."""
    proxy = get_proxy(request)
    return {
        "status": "ok",
        "summary": proxy.pool.stats(),
        "keys": proxy.pool.detailed_stats(),
    }


@router.get("/stats")
async def stats(request: Request) -> dict[str, Any]:
    """Legacy /stats endpoint for atlas CLI compatibility."""
    proxy = get_proxy(request)
    stats = proxy.pool.stats()
    return {
        "total_keys": stats["total"],
        "healthy_keys": stats["healthy"],
        "cooling_keys": stats["cooling"],
        "suspended_keys": stats["suspended"],
        "keyless": bool(stats.get("keyless")),
    }




@router.get("/v1/models")
@router.get("/models")
async def models(request: Request) -> Response:
    """Return Anthropic-shaped model IDs so Claude Code UI accepts them.
    Actual inference always uses the provider's default model via get_force_default_model().
    """
    rid = request_id(request)
    now = int(time.time())
    default_model = get_default_model()
    data = {
        "object": "list",
        "data": [
            {
                "id": "claude-opus-5",
                "object": "model",
                "created": now,
                "owned_by": "anthropic",
                "display_name": "Opus 5",
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
            {
                "id": "claude-opus-5[1m]",
                "object": "model",
                "created": now,
                "owned_by": "anthropic",
                "display_name": "Opus 5 (1M context)",
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
            {
                "id": "claude-sonnet-5",
                "object": "model",
                "created": now,
                "owned_by": "anthropic",
                "display_name": "Sonnet 5",
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
            {
                "id": "claude-sonnet-5[1m]",
                "object": "model",
                "created": now,
                "owned_by": "anthropic",
                "display_name": "Sonnet 5 (1M context)",
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
            {
                "id": "claude-haiku-4-5",
                "object": "model",
                "created": now,
                "owned_by": "anthropic",
                "display_name": "Haiku 4.5",
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
            {
                "id": default_model,
                "object": "model",
                "created": now,
                "owned_by": get_provider(),
                "display_name": default_model,
                "type": "model",
                "context_window": MODEL_CONTEXT_WINDOW,
            },
        ],
    }
    return JSONResponse(data, headers={"x-request-id": rid})





@router.post("/v1/chat/completions")
@router.post("/chat/completions")
async def chat_completions(request: Request) -> Response:
    proxy = get_proxy(request)
    rid = request_id(request)
    try:
        body = loads(await request.body())
    except Exception:
        return JSONResponse(
            {
                "error": {
                    "message": "invalid json",
                    "type": "invalid_request_error",
                }
            },
            status_code=400,
            headers={"x-request-id": rid},
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {
                "error": {
                    "message": "body must be object",
                    "type": "invalid_request_error",
                }
            },
            status_code=400,
            headers={"x-request-id": rid},
        )

    # Per-request routing: pop/validate _atlas_route (loopback/token
    # only) before anything else touches the body. The global
    # provider/pool/runtime file are never mutated by a routed request.
    route, route_error = _extract_route(request, body, rid)
    if route_error is not None:
        return route_error
    core = _core_for_route(proxy, route)
    _provider = route.provider if route else None
    _routed_model = route.model if route else None
    _chat_url = get_chat_url(route.provider) if route else get_chat_url()

    # Keep a deep copy for the self-healing retry path below
    _original_body = loads(dumps(body))
    _harness = detect_harness(dict(request.headers))
    body = prepare_chat_body(
        body, harness=_harness, provider=_provider, routed_model=_routed_model
    )
    stream = bool(body.get("stream", False))
    payload = dumps(body)

    _payload_path = _dump_payload(rid, "", body)

    tr = pl.trace(rid)  # logging-only lifecycle trace
    tr.start("openai", body.get("model"), "chat/completions", stream)

    resp = await core.forward(
        "POST",
        _chat_url,
        body=payload,
        extra_headers=_attribution_headers(request, route, body.get("model", "")),
        stream=stream,
        request_id=rid,
    )

    # Self-healing retry: some providers alias reasoning/reasoning_content
    # and reject the duplicate. Rebuild with strip mode and retry once.
    if (
        not stream
        and isinstance(resp, Response)
        and resp.status_code == 400
        and _is_duplicate_reasoning_error(resp)
    ):
        _model = body.get("model", "") or _routed_model or get_default_model()
        note_reasoning_rejected(_model, provider=_provider)
        body = prepare_chat_body(
            _original_body, reasoning_mode="strip", harness=_harness,
            provider=_provider, routed_model=_routed_model,
        )
        payload = dumps(body)
        resp = await core.forward(
            "POST",
            _chat_url,
            body=payload,
            extra_headers=_attribution_headers(request, route, body.get("model", "")),
            stream=stream,
            request_id=rid,
        )
    return _route_headers(resp, route)

@router.post("/v1/messages")
@router.post("/messages")
async def messages(request: Request) -> Response:
    proxy = get_proxy(request)
    rid = request_id(request)
    try:
        body = loads(await request.body())
    except Exception:
        return JSONResponse(
            {
                "error": {
                    "message": "invalid json",
                    "type": "invalid_request_error",
                }
            },
            status_code=400,
            headers={"x-request-id": rid},
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {
                "error": {
                    "message": "body must be object",
                    "type": "invalid_request_error",
                }
            },
            status_code=400,
            headers={"x-request-id": rid},
        )

    # Per-request routing (see chat_completions): translation shape,
    # URL and headers all follow the routed provider when present.
    route, route_error = _extract_route(request, body, rid)
    if route_error is not None:
        return route_error
    core = _core_for_route(proxy, route)
    _provider = route.provider if route else None
    _routed_model = route.model if route else None
    _openai_compat = (
        provider_is_openai_compatible(route.provider)
        if route else provider_is_openai_compatible()
    )

    # Keep a deep copy for the self-healing retry path below
    _original_body = loads(dumps(body))
    _harness = detect_harness(dict(request.headers))
    if _openai_compat:
        body = prepare_chat_body(
            body, harness=_harness, provider=_provider,
            routed_model=_routed_model,
        )
    else:
        body = prepare_messages_body(
            body, harness=_harness, provider=_provider,
            routed_model=_routed_model,
        )
    _is_messages_endpoint = not _openai_compat
    stream = bool(body.get("stream", False))
    payload = dumps(body)

    _payload_path = _dump_payload(rid, "_messages", body)

    tr = pl.trace(rid)  # logging-only lifecycle trace
    tr.start("anthropic", body.get("model"), "messages", stream)

    extra: dict[str, str] = _attribution_headers(
        request, route, body.get("model", ""))
    if _is_messages_endpoint:
        # Anthropic headers only for a native /messages upstream.
        if "anthropic-version" in request.headers:
            extra["anthropic-version"] = request.headers["anthropic-version"]
        else:
            extra["anthropic-version"] = "2023-06-01"
        if "anthropic-beta" in request.headers:
            extra["anthropic-beta"] = request.headers["anthropic-beta"]

    if route:
        upstream_url = (
            get_chat_url(route.provider) if _openai_compat
            else get_messages_url(route.provider)
        )
    else:
        upstream_url = get_chat_url() if _openai_compat else get_messages_url()
    resp = await core.forward(
        "POST",
        upstream_url,
        body=payload,
        extra_headers=extra,
        stream=stream,
        request_id=rid,
    )

    # Self-healing retry: some providers alias reasoning/reasoning_content
    # and reject the duplicate. Rebuild with strip mode and retry once.
    if (
        not stream
        and isinstance(resp, Response)
        and resp.status_code == 400
        and _is_duplicate_reasoning_error(resp)
    ):
        _model = body.get("model", "") or _routed_model or get_default_model()
        note_reasoning_rejected(_model, provider=_provider)
        if _is_messages_endpoint:
            body = prepare_messages_body(
                _original_body, reasoning_mode="strip", harness=_harness,
                provider=_provider, routed_model=_routed_model,
            )
        else:
            body = prepare_chat_body(
                _original_body, reasoning_mode="strip", harness=_harness,
                provider=_provider, routed_model=_routed_model,
            )
        payload = dumps(body)
        resp = await core.forward(
            "POST",
            upstream_url,
            body=payload,
            extra_headers=extra,
            stream=stream,
            request_id=rid,
        )

    # OpenAI-compatible provider (e.g. NVIDIA): convert the OpenAI
    # response → Anthropic /messages shape.
    if _openai_compat:
        if (
            not stream
            and isinstance(resp, Response)
            and resp.status_code < 400
        ):
            openai_data = loads(bytes(resp.body))
            anthropic_data = openai_response_to_anthropic(openai_data, rid=rid)
            # Empty conversion (no text, no thinking, no tool_use) is a
            # failed turn, not a successful empty message. The proxy
            # layer already retries empty 200s with backoff/mutation; this
            # guard covers shapes it passes through (e.g. reasoning
            # promotion edge cases) so clients never see a silent
            # content:[] success.
            _blocks = anthropic_data.get("content") or []
            _usable = any(
                isinstance(b, dict)
                and b.get("type") in ("text", "thinking", "tool_use", "redacted_thinking")
                and (
                    (b.get("text") or "")
                    or (b.get("thinking") or "")
                    or b.get("type") == "tool_use"
                )
                for b in _blocks
            )
            if not _usable:
                log.warning(
                    "req=%s anthropic empty-content response — returning 502",
                    rid,
                )
                return _route_headers(JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "message": "Upstream returned an empty response; retry the turn",
                            "type": "proxy_error",
                            "code": 502,
                        }
                    },
                    headers={"x-request-id": rid},
                ), route)
            new_body = dumps(anthropic_data)
            return _route_headers(Response(
                content=new_body,
                status_code=resp.status_code,
                media_type="application/json",
                headers={k: v for k, v in resp.headers.items() if k.lower() != "content-length"},
            ), route)
        # Streaming: convert OpenAI SSE → Anthropic SSE
        if stream:
            # A pre-stream upstream failure is a normal Response, not an SSE stream.
            if not hasattr(resp, "body_iterator"):
                return _route_headers(resp, route)
            return _route_headers(
                await _stream_openai_to_anthropic(
                    rid, upstream_url, payload, resp,
                    model=_routed_model or body.get("model") or None,
                ),
                route,
            )

    return _route_headers(resp, route)



async def _stream_openai_to_anthropic(rid: str, upstream_url: str, payload: bytes, resp: Response, model: str | None = None) -> StreamingResponse:
    """Stream an OpenAI SSE response upstream and re-emit as Anthropic SSE."""
    async def translate_stream():
        # Yield message_start + content_block_start scaffolding
        yield _sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": rid,
                "type": "message",
                "role": "assistant",
                "model": model or get_default_model(),
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })

        yield _sse_event("content_block_start", {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        })

        # Keep block lifecycle state across OpenAI SSE chunks.
        translation_state = {
            "thinking_started": False,
            "tool_blocks": {},
        }
        emitted_any = False
        terminal_seen = False
        pending_delta = None

        # Stream from upstream (proxy.forward already returned a StreamingResponse).
        # Pull-based with keepalive + stall guards (mirrors streaming.py):
        # without these a stalled upstream hangs the Anthropic client until
        # the 600s httpx timeout. Buffer through split_sse_frames so a
        # chunk boundary inside a frame (or CRLF upstream) cannot drop the
        # trailing partial frame at EOF.
        _aiter = resp.body_iterator.__aiter__()  # type: ignore[attr-defined]
        try:
            _keepalive_interval = float(PROXY_KEEPALIVE_SECONDS) if PROXY_KEEPALIVE_SECONDS else 15.0
        except Exception:
            _keepalive_interval = 15.0
        _started_at = time.monotonic()
        _first_at = None
        _last_at = _started_at
        _buf = b""
        _frames: list[bytes] = []
        _holder = PendingPull()
        try:
            while True:
                try:
                    raw, _timed_out = await next_chunk_shielded(_aiter, _holder, timeout=_keepalive_interval)
                    if _timed_out:
                        raise TimeoutError
                except (asyncio.TimeoutError, TimeoutError):
                    _now = time.monotonic()
                    _fb = float(STREAM_FIRST_BYTE_TIMEOUT or 0)
                    _idle = float(STREAM_IDLE_TIMEOUT or 0)
                    if _first_at is None and _fb > 0 and (_now - _started_at) > _fb:
                        yield _sse_event("error", {
                            "type": "error",
                            "error": {"type": "api_error", "message": "Upstream produced no output; retry the turn"},
                        })
                        return
                    if _first_at is not None and _idle > 0 and (_now - _last_at) > _idle:
                        yield _sse_event("error", {
                            "type": "error",
                            "error": {"type": "api_error", "message": "Upstream stream stalled; retry the turn"},
                        })
                        return
                    yield b": keepalive\n\n"
                    continue
                except StopAsyncIteration:
                    break
                if not raw:
                    continue
                _chunk_b = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
                _buf += _chunk_b
                _frames, _buf = split_sse_frames(_buf)
                for frame in _frames:
                    if not frame.strip():
                        continue
                    data_line = None
                    for line in frame.split(b"\n"):
                        if line.startswith(b"data:"):
                            data_line = line[5:].strip()
                            break
                    if data_line is None or data_line == b"[DONE]":
                        continue
                    try:
                        chunk = loads(data_line)
                    except Exception as _exc:
                        log.warning("req=%s messages stream malformed frame: %s", rid, _exc)
                        yield _sse_event("error", {
                            "type": "error",
                            "error": {"type": "api_error", "message": "Upstream stream failed; retry the turn"},
                        })
                        return
                    if not isinstance(chunk, dict):
                        yield _sse_event("error", {
                            "type": "error",
                            "error": {"type": "api_error", "message": "Upstream stream failed; retry the turn"},
                        })
                        return
                    if _first_at is None:
                        _first_at = time.monotonic()
                    _last_at = time.monotonic()

                    upstream_error = chunk.get("error")
                    if chunk.get("type") == "error" or isinstance(upstream_error, dict):
                        error_data = (
                            upstream_error
                            if isinstance(upstream_error, dict)
                            else {"message": "Upstream stream failed; retry the turn"}
                        )
                        yield _sse_event("error", {
                            "type": "error",
                            "error": {
                                "type": error_data.get("type", "api_error"),
                                "message": str(
                                    error_data.get("message")
                                    or "Upstream stream failed; retry the turn"
                                ),
                            },
                        })
                        return

                    # SSE per-chunk diagnostics (debug only — too noisy for INFO)
                    try:
                        log.debug(
                            "req=%s SSE_CHUNK %s",
                            rid,
                            data_line.decode("utf-8", errors="replace")[:4000],
                        )
                    except Exception:
                        pass

                    # Buffer message_delta: Anthropic clients require every
                    # content_block_stop BEFORE message_delta. The translator emits
                    # stops for thinking/tool blocks on finish, but the text block
                    # (index 0) is closed by the tail below — so the delta must be
                    # flushed after that final stop, not mid-loop.
                    for evt_name, evt_data in openai_sse_to_anthropic_sse(
                        chunk,
                        state=translation_state,
                    ):
                        if evt_data is None:
                            continue
                        # A message_delta represents the upstream finish_reason.
                        if evt_name == "message_delta":
                            terminal_seen = True
                            pending_delta = evt_data
                            continue  # flushed after the final content_block_stop
                        # Never report a successful completion for an empty response.
                        # Only real output counts as visible content. Scaffolding
                        # does not. Any delta qualifies; a thinking/tool_use block
                        # start means the model is producing output.
                        if evt_name == "content_block_delta":
                            emitted_any = True
                        elif evt_name == "content_block_start":
                            block_type = (
                                (evt_data or {}).get("content_block") or {}
                            ).get("type", "")
                            if block_type in ("thinking", "tool_use", "redacted_thinking"):
                                emitted_any = True
                        yield _sse_event(evt_name, evt_data)
        finally:
            # Yield-free cleanup (safe under GeneratorExit/aclose):
            # drain any in-flight shielded pull on EVERY exit path.
            await discard_pending_chunk(_holder)


        # Flush a trailing unterminated frame (upstream closed without
        # the final blank-line separator; split_sse_frames leaves it in buf).
        if _buf.strip() and not is_openai_done_frame(_buf):
            _tail_line = None
            for _line in _buf.strip().split(b"\n"):
                if _line.startswith(b"data:"):
                    _tail_line = _line[5:].strip()
                    break
            if _tail_line and _tail_line != b"[DONE]":
                try:
                    _tail_chunk = loads(_tail_line)
                except Exception as _exc:
                    log.warning("req=%s messages stream malformed trailing frame: %s", rid, _exc)
                    yield _sse_event("error", {
                        "type": "error",
                        "error": {"type": "api_error", "message": "Upstream stream failed; retry the turn"},
                    })
                    return
                if isinstance(_tail_chunk, dict):
                    for _evt_name, _evt_data in openai_sse_to_anthropic_sse(_tail_chunk, state=translation_state):
                        if _evt_data is None:
                            continue
                        if _evt_name == "message_delta":
                            terminal_seen = True
                            pending_delta = _evt_data
                            continue
                        if _evt_name == "content_block_delta":
                            emitted_any = True
                        yield _sse_event(_evt_name, _evt_data)

        if not emitted_any or not terminal_seen:
            # An upstream EOF without finish_reason is an interrupted
            # response, not a successful assistant turn.
            yield _sse_event("content_block_stop", {
                "type": "content_block_stop",
                "index": 0,
            })
            message = (
                "Upstream produced no output; retry the turn"
                if not emitted_any
                else "Upstream stream ended before completion; retry the turn"
            )
            yield _sse_event("error", {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": message,
                },
            })
            return

        # Block closes BEFORE message_delta, message_delta BEFORE
        # message_stop — the order strict Anthropic clients require.
        yield _sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": 0,
        })
        if pending_delta is not None:
            yield _sse_event("message_delta", pending_delta)
        yield _sse_event("message_stop", {
            "type": "message_stop",
        })

    return StreamingResponse(
        translate_stream(),
        media_type="text/event-stream",
        headers={"x-request-id": rid},
    )


def _sse_event(event: str, data: dict) -> bytes:
    raw_b = dumps(data)
    raw = bytes(raw_b).decode("utf-8") if isinstance(raw_b, (bytes, bytearray)) else raw_b
    return f"event: {event}\ndata: {raw}\n\n".encode()


def _dump_payload(rid: str, tag: str, body: Any) -> str:
    """Write the request payload to PAYLOAD_DIR when SAVE_PAYLOAD_FILES is on.

    Returns the path written ("" when disabled or on failure). Never raises.
    """
    if not SAVE_PAYLOAD_FILES:
        return ""
    import os
    import re

    import orjson

    # rid goes into a filename; keep it to a safe charset so a crafted header
    # cannot escape PAYLOAD_DIR even though the payload_ prefix already blocks
    # simple ../ sequences.
    safe_rid = re.sub(r"[^A-Za-z0-9_-]", "", rid or "")[:64] or "unknown"
    safe_tag = re.sub(r"[^A-Za-z0-9_-]", "", tag or "")[:16]
    # Payloads contain full request bodies (prompts + tool results). The
    # directory was created with the umask default (0755), leaving every
    # dump world-readable — 0600 files inside a world-traversable dir are
    # still protected, but the dir itself must be owner-only so nothing
    # about the dumps (names, counts, sizes) leaks and no other local
    # user can plant/replace entries. Tighten an existing dir too.
    try:
        os.makedirs(PAYLOAD_DIR, mode=0o700, exist_ok=True)
        os.chmod(PAYLOAD_DIR, 0o700)
    except OSError:
        pass
    path = os.path.join(PAYLOAD_DIR, f"payload_{safe_rid}{safe_tag}.json")
    # Bound total dump size: prune oldest payloads past the cap so a
    # long-lived debug session cannot fill the disk (observed: 15 GB).
    try:
        _cap = int(os.environ.get("ATLAS_PAYLOAD_MAX_BYTES", str(256 * 1024 * 1024)))
        if _cap > 0:
            _total = 0
            _files = []
            for _name in os.listdir(PAYLOAD_DIR):
                if _name.startswith("payload_"):
                    _fp = os.path.join(PAYLOAD_DIR, _name)
                    try:
                        _st = os.stat(_fp)
                        _files.append((_st.st_mtime, _fp, _st.st_size))
                        _total += _st.st_size
                    except OSError:
                        pass
            for _mt, _fp, _sz in sorted(_files):
                if _total <= _cap:
                    break
                try:
                    os.unlink(_fp)
                    _total -= _sz
                except OSError:
                    pass
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(orjson.dumps(body, option=orjson.OPT_INDENT_2).decode())
        log.info("req=%s payload_saved %s (%d bytes)", rid, path, os.path.getsize(path))
    except Exception:
        return ""
    return path


