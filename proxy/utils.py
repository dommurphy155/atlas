"""JSON helpers, request IDs, and miscellaneous utilities."""

from __future__ import annotations

import uuid
from typing import Any

import orjson
from fastapi import Request, WebSocket


def dumps(obj: Any) -> bytes:
    return orjson.dumps(obj)


def loads(data: bytes | str) -> Any:
    if isinstance(data, str):
        data = data.encode()
    return orjson.loads(data)


def request_id(request: Request) -> str:
    return (
        request.headers.get("x-request-id")
        or request.headers.get("x-client-request-id")
        or uuid.uuid4().hex[:16]
    )


def ws_request_id(ws: WebSocket) -> str:
    return (
        ws.headers.get("x-request-id")
        or ws.headers.get("x-client-request-id")
        or uuid.uuid4().hex[:16]
    )


def is_openai_done_frame(frame: bytes) -> bool:
    """True for OpenAI-style end markers that break some Anthropic clients."""
    text = frame.replace(b"\r\n", b"\n").strip()
    if not text:
        return True
    for line in text.split(b"\n"):
        line = line.strip()
        if line.startswith(b"data:"):
            payload = line[5:].strip()
            if payload == b"[DONE]":
                return True
        if line == b"event: data":
            if b"[DONE]" in text:
                return True
    return False


async def next_chunk_shielded(aiter, pending_task, timeout: float):
    """Pull the next chunk from *aiter* without cancelling it on timeout.

    ``asyncio.wait_for(aiter.__anext__(), timeout)`` CANCELS the underlying
    generator when the timeout fires. When *aiter* is itself a generator
    (e.g. ``streaming.event_generator`` suspended inside its own
    ``wait_for(upstream)``), that cancellation propagates inward: the
    inner wait is cancelled, cleanup runs, and a slow-but-alive stream
    (a reasoning model thinking) is killed as "client_cancelled".

    Shielding the pull into a task lets the timeout abandon *waiting*
    without touching the generator: the same task is re-awaited next
    round, so the stream survives arbitrarily many keepalive timeouts.
    The task must be awaited to completion by the caller on every path
    (including timeout-failure paths) — see
    ``discard_pending_chunk``.

    Returns ``(chunk, None)`` on success (``chunk`` may be ``b""``),
    ``(None, task)`` on timeout (keep awaiting *task*), and raises
    ``StopAsyncIteration`` at EOF.
    """
    import asyncio as _asyncio

    task = pending_task
    if task is None:
        task = _asyncio.ensure_future(aiter.__anext__())
    try:
        chunk = await _asyncio.wait_for(_asyncio.shield(task), timeout=timeout)
    except TimeoutError:
        return None, task
    return chunk, None


async def discard_pending_chunk(task) -> None:
    """Consume/cancel a shielded pull task left over on an exit path.

    The task is shielded, so cancelling the *wrapper* never touched it;
    here we cancel the task itself and drain it so the underlying
    generator is closed (its ``finally`` runs) instead of leaking a
    suspended pull.
    """
    if task is None:
        return
    task.cancel()
    try:
        await task
    except BaseException:
        pass
