"""ProxyCore — HTTP forwarding, SSE streaming, connection pool."""

from __future__ import annotations

import asyncio
import json as _json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import prettylog as pl
from .classify import (  # noqa: F401 — re-exported surface (tests/callers)
    _400_REPAIR_FIELDS,
    _400_REPAIR_MAX_ATTEMPTS,
    _AUTH_CODE_TOKENS,
    _KIND_TO_STATUS,
    _NON_RETRYABLE_PROMPT_KINDS,
    _PERMISSION_CODE_TOKENS,
    _classify_403,
    _classify_sse_frame,
    _enforce_default_model,
    _is_agentic_harness_gate,
    _is_content_sse_frame,
    _is_empty_response_body,
    _quiet_cleanup,
    _repair_fields_for_status,
    _strip_body_fields,
    _unsupported_params_from_body,
)
from .config import (
    CONNECT_TIMEOUT,
    EMPTY_RESPONSE_MAX_RETRIES,
    FREE_MODEL_MAX_CONCURRENT,
    HEALTH_CHECK_INTERVAL,
    KEEPALIVE_EXPIRY,
    MAX_CONNECTIONS,
    MAX_KEEPALIVE_CONNECTIONS,
    MAX_RESPONSE_BYTES,
    MAX_RETRIES,
    NVIDIA_MAX_REPAIR_ATTEMPTS,
    POOL_TIMEOUT,
    PREWARM_INTERVAL,
    READ_TIMEOUT,
    RETRY_STATUSES,
    STREAM_FIRST_BYTE_TIMEOUT,
    UPSTREAM_REFERER,
    UPSTREAM_TITLE,
    WRITE_TIMEOUT,
    get_default_model,  # noqa: F401 — monkeypatch seam (tests patch proxy.proxy.*)
    get_force_default_model,  # noqa: F401 — monkeypatch seam
    get_logger,
    get_models_url,
    provider_is_openai_compatible,
)
from .keypool import KeyPool
from .streaming import _StreamForwardMixin
from .utils import dumps, is_openai_done_frame, loads

log = get_logger(__name__)


class ProxyCore(_StreamForwardMixin):
    def __init__(self, pool: KeyPool, provider: str = "openrouter") -> None:
        self.pool = pool
        self.provider = provider
        self.client: httpx.AsyncClient | None = None
        self._prewarm_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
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
        self, key: str, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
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
        unchanged (the former duplicate ``iter_upstream_sse`` path was deleted in the cleanup).
        """
        probe_deadline = time.monotonic() + float(STREAM_FIRST_BYTE_TIMEOUT or 30.0)
        buffered: list[bytes] = []
        saw_content = False
        saw_done = False
        prompt_fault: dict | None = None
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
            await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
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
        await _quiet_cleanup(self.pool.mark_error, key_idx, 502, what="mark_error", rid=request_id)
        await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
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
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        stream: bool = False,
        request_id: str = "",
    ) -> Response | StreamingResponse:
        assert self.client is not None
        last_error: Exception | None = None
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
                            except Exception as _e:  # noqa: BLE001 — logging only
                                log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                        _err_body = bytes(result.body) if isinstance(result, Response) and hasattr(result, "body") else b""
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
                            except Exception as _e:  # noqa: BLE001 — logging only
                                log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                        except Exception as _e:  # noqa: BLE001 — logging only
                            log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                        except Exception as _e:  # noqa: BLE001 — logging only
                            log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                            except Exception as _e:  # noqa: BLE001 — logging only
                                log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                                    except Exception as _e:  # noqa: BLE001 — logging only
                                        log.debug("req=%s observe_usage failed: %s", request_id, _e)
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
                            except Exception as _e:  # noqa: BLE001 — logging only
                                log.debug("req=%s trace.retry failed: %s", request_id, _e)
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
                    except Exception as _e:  # noqa: BLE001 — logging only
                        log.debug("req=%s observe_usage failed: %s", request_id, _e)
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
        headers: dict[str, str],
        body: bytes | None,
        key_idx: int,
        request_id: str,
    ) -> tuple[Any, int, float] | Response:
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

