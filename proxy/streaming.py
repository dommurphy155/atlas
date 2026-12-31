"""Streaming forward path for ProxyCore (extracted from proxy.py)."""
from __future__ import annotations

import asyncio
import json as _json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import Response
from fastapi.responses import StreamingResponse

from . import prettylog as pl
from .classify import (
    _KIND_TO_STATUS,
    _NON_RETRYABLE_PROMPT_KINDS,
    _classify_sse_frame,
    _is_content_sse_frame,
    _quiet_cleanup,
)
from .config import (
    PROXY_KEEPALIVE_SECONDS,
    STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_IDLE_TIMEOUT,
    get_logger,
)
from .rust_sse_shadow import LiveShadowTap
from .translation import split_sse_frames
from .utils import is_openai_done_frame

log = get_logger(__name__)


class _StreamForwardMixin:
    # Attributes/methods supplied by ProxyCore (the mixin host).
    pool: Any
    _free_sem: Any

    async def _open_upstream_stream(self, *args: Any, **kwargs: Any) -> Any: ...
    async def _probe_empty_openai_stream(self, *args: Any, **kwargs: Any) -> Any: ...

    async def _stream_terminal_tail(self, *, is_messages, saw_content, saw_message_stop, stream_error, stream_error_reason, error_emitted, request_id, key_idx, t0, upstream, free_sem_acquired) -> AsyncIterator[bytes]:
        """Terminal frames + key accounting after the read loop ends.

        Yields synthesized stop/error frames exactly as the inline finally
        block did, then marks success/failure and releases upstream, the
        pool slot, and (only when acquired) the free-tier semaphore.
        """
        if is_messages and saw_content and not saw_message_stop and not stream_error:
            log.warning(
                "req=%s synthesizing message_stop after incomplete upstream (stream_error=%s reason=%s)",
                request_id, stream_error, stream_error_reason,
            )
            yield (
                b'event: message_delta\n'
                b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                b'"usage":{"output_tokens":0}}\n\n'
                b'event: message_stop\n'
                b'data: {"type":"message_stop"}\n\n'
            )
        elif is_messages and not saw_message_stop and stream_error:
            if not error_emitted and stream_error_reason != "client_cancelled":
                yield (
                    b'event: error\n'
                    b'data: {"type":"error","error":{"type":"api_error",'
                    b'"message":"Upstream stream failed; retry the turn"}}\n\n'
                )
        if not is_messages and stream_error and not error_emitted and stream_error_reason != "client_cancelled":
            yield (
                b'data: {"error":{"type":"upstream_error",'
                b'"message":"Upstream stream failed; retry the turn"}}\n\n'
            )
        # Cleanup lives in _stream_cleanup (no yields) so the finally in
        # event_generator can await it even under GeneratorExit, where
        # yielding raises RuntimeError and previously leaked the slot.
        await self._stream_cleanup(
            stream_error=stream_error, stream_error_reason=stream_error_reason,
            request_id=request_id, key_idx=key_idx, t0=t0, upstream=upstream,
            free_sem_acquired=free_sem_acquired,
        )

    async def _stream_cleanup(self, *, stream_error, stream_error_reason, request_id, key_idx, t0, upstream, free_sem_acquired) -> None:
        """Key accounting + upstream close. Contains NO yields, so it is
        awaitable from a generator finally during GeneratorExit (client
        disconnect via aclose) — the exact path that previously leaked
        the free-tier semaphore slot and in-flight count forever."""
        client_cancelled = stream_error_reason == "client_cancelled"
        if not stream_error and not client_cancelled:
            await _quiet_cleanup(
                self.pool.mark_success, key_idx, (time.perf_counter() - t0) * 1000,
                what="mark_success", rid=request_id,
            )
        _tr = pl.trace(request_id)
        if not stream_error and not client_cancelled:
            _tr.finish(status=200)
        else:
            _tr.fail(status=599, phase="upstream", error=f"upstream closed early / mid-stream error ({stream_error_reason})")
        await _quiet_cleanup(upstream.aclose, what="upstream.aclose", rid=request_id)
        await _quiet_cleanup(self.pool.release, key_idx, what="pool.release", rid=request_id)
        if free_sem_acquired:
            await _quiet_cleanup(self._free_sem.release, what="free_sem.release", rid=request_id)

    async def _stream_forward(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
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
        upstream, key_idx, t0, free_sem_acquired = result
        probed_iter = None
        is_messages_url = "/messages" in url
        if not is_messages_url:
            probed = await self._probe_empty_openai_stream(
                upstream, key_idx, request_id, free_sem_acquired=free_sem_acquired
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
            # Shadow-only Rust SSE comparison tap on the raw upstream
            # chunks. Flag off (default) it retains nothing and
            # schedules nothing; flag on it compares a bounded copy
            # in the background after the stream ends. Either way the
            # bytes yielded below are always the Python loop's own.
            shadow_tap = LiveShadowTap(request_id)
            upstream_eof = False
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
                            await _quiet_cleanup(self.pool.mark_error, key_idx, 504, what="mark_error", rid=request_id)
                            break
                        if first_content_at is not None and idle > 0 and (now - last_content_at) > idle:
                            stream_error = True
                            stream_error_reason = "idle_timeout"
                            log.warning(
                                "req=%s key_idx=%d stream idle timeout after %.0fs",
                                request_id, key_idx, idle,
                            )
                            await _quiet_cleanup(self.pool.mark_error, key_idx, 504, what="mark_error", rid=request_id)
                            break
                        # No data from upstream → emit client keepalive and keep waiting
                        if not stream_error:
                            yield b": keepalive\n\n"
                            yielded_any = True
                        continue
                    except StopAsyncIteration:
                        upstream_eof = True
                        break

                    shadow_tap.feed(raw)
                    if not raw:
                        continue
                    buf += raw

                    frames, buf = split_sse_frames(buf)
                    for frame in frames:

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
                                await _quiet_cleanup(self.pool.mark_error, key_idx, err_status, what="mark_error", rid=request_id)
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
                        except Exception as _e:  # noqa: BLE001 — logging only
                            log.debug("req=%s observe_sse_frame failed: %s", request_id, _e)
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
                    except Exception as _e:  # noqa: BLE001 — logging only
                        log.debug("req=%s observe_sse_frame failed: %s", request_id, _e)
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
                    await _quiet_cleanup(self.pool.mark_error, key_idx, 502, what="mark_error", rid=request_id)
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
                    await _quiet_cleanup(self.pool.mark_error, key_idx, 502, what="mark_error", rid=request_id)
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
                await _quiet_cleanup(self.pool.mark_error, key_idx, 599, what="mark_error", rid=request_id)
            except asyncio.CancelledError:
                stream_error = True
                stream_error_reason = "client_cancelled"
                log.info("req=%s stream cancelled by client", request_id)
                raise
            except Exception as e:
                stream_error = True
                stream_error_reason = f"mid_stream_error/{type(e).__name__}: {e}"
                log.warning("req=%s stream mid-body error: %s", request_id, e)
                await _quiet_cleanup(self.pool.mark_error, key_idx, 500, what="mark_error", rid=request_id)
            finally:
                # Two-phase finally. Phase 1 yields the synthesized
                # terminal frames (normal completion). Phase 2 awaits
                # the yield-free _stream_cleanup UNCONDITIONALLY unless
                # phase 1 completed — because under GeneratorExit
                # (aclose on client disconnect) any yield raises
                # RuntimeError, and the old single-phase finally died
                # there, leaking the free-tier semaphore slot and the
                # key's in-flight count for the life of the process.
                # _stream_terminal_tail also ends by awaiting
                # _stream_cleanup, so a completed phase 1 means cleanup
                # already ran; phase 2 covers every interrupted path.
                # A stray double-run is harmless: pool.release clamps
                # at 0 and _quiet_cleanup logs (never raises) failures.
                # Schedule the shadow comparison (no-op flag off).
                # Sync + never raises, so it is safe here even under
                # GeneratorExit; the comparison itself runs later in
                # a bounded background task and only logs metadata.
                shadow_tap.finish(
                    outcome=(
                        "cancelled"
                        if stream_error_reason == "client_cancelled"
                        else "error" if stream_error
                        else "complete" if upstream_eof
                        else "interrupted"
                    )
                )
                _tail_completed = False
                _tail_exc: BaseException | None = None
                try:
                    async for _tail in self._stream_terminal_tail(
                        is_messages=is_messages, saw_content=saw_content,
                        saw_message_stop=saw_message_stop, stream_error=stream_error,
                        stream_error_reason=stream_error_reason, error_emitted=error_emitted,
                        request_id=request_id, key_idx=key_idx, t0=t0, upstream=upstream,
                        free_sem_acquired=free_sem_acquired,
                    ):
                        yield _tail
                    _tail_completed = True
                except BaseException as _e:  # noqa: BLE001 — GeneratorExit is BaseException, NOT Exception
                    _tail_exc = _e
                    if stream_error_reason != "client_cancelled":
                        stream_error_reason = "client_cancelled"
                    log.debug("req=%s terminal tail interrupted: %s", request_id, _e)
                if not _tail_completed:
                    await self._stream_cleanup(
                        stream_error=stream_error,
                        stream_error_reason=stream_error_reason,
                        request_id=request_id, key_idx=key_idx, t0=t0,
                        upstream=upstream, free_sem_acquired=free_sem_acquired,
                    )
                if _tail_exc is not None:
                    raise _tail_exc

        return StreamingResponse(
            event_generator(),
            status_code=upstream.status_code,
            headers=out_headers,
            media_type="text/event-stream",
        )
