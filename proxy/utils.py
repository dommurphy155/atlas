"""JSON helpers, request IDs, and miscellaneous utilities."""

from __future__ import annotations

import uuid
from typing import Any

import orjson
from fastapi import Request, WebSocket

from .config import get_logger

log = get_logger(__name__)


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


PENDING_PULL_DRAIN_TIMEOUT: float = 2.0
"""Bound (seconds) for draining a cancelled shielded pull task.

Long enough for a well-behaved generator's ``finally`` (upstream close,
pool release) to run; short enough that a wedged generator cannot hang
stream teardown forever.
"""


class PendingPull:
    """Caller-owned holder for a shielded pull task.

    The translator creates this holder *before* the read loop and owns it
    for the loop's whole lifetime, so the task reference exists — and can
    always be drained via ``discard_pending_chunk`` — on every exit path,
    including cancellation raised inside ``next_chunk_shielded`` and
    ``GeneratorExit`` from ``aclose()``. The helper never returns the
    task as a bare value that a raise could lose.
    """

    __slots__ = ("task",)

    def __init__(self) -> None:
        self.task = None


async def next_chunk_shielded(aiter, holder: PendingPull, timeout: float):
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
    The task lives in *holder* (caller-owned) from the moment it is
    created, so no raise can orphan it — see ``discard_pending_chunk``,
    which every exit path must call.

    Returns ``(chunk, False)`` on success (``chunk`` may be ``b""``),
    ``(None, True)`` on timeout (keep awaiting *holder.task*), raises
    ``StopAsyncIteration`` at EOF, and propagates *outer* cancellation
    as ``CancelledError`` with ``holder.task`` still intact — the
    caller's ``finally`` drains it.
    """
    import asyncio as _asyncio

    if holder.task is None:
        holder.task = _asyncio.ensure_future(aiter.__anext__())
    try:
        chunk = await _asyncio.wait_for(_asyncio.shield(holder.task), timeout=timeout)
    except TimeoutError:
        return None, True
    holder.task = None
    return chunk, False


async def discard_pending_chunk(holder: PendingPull) -> None:
    """Cancel + bounded-drain the shielded pull in *holder*, if any.

    Used from yield-free ``finally`` blocks (safe under ``GeneratorExit``
    from ``aclose()``): cancelling the task itself closes the underlying
    generator, so its ``finally`` runs instead of leaking a suspended
    pull. The drain is bounded (``PENDING_PULL_DRAIN_TIMEOUT``) and
    shielded, so a wedged generator cannot hang teardown, and an outer
    cancellation arriving mid-drain re-raises ``CancelledError`` after
    scheduling the drain — it is never swallowed into a normal return
    that would let the caller yield into a closing generator.

    Exceptions from the cancelled pull are part of its cleanup, not
    client output: logged at debug, never propagated.
    """
    import asyncio as _asyncio

    task = holder.task
    holder.task = None
    if task is None:
        return
    task.cancel()
    try:
        await _asyncio.wait_for(
            _asyncio.shield(task), timeout=PENDING_PULL_DRAIN_TIMEOUT
        )
    except TimeoutError:
        # Wedged generator: abandon the drain. The task keeps running in
        # the background until the loop closes it; nothing here can wait
        # longer without hanging teardown.
        log.debug("shielded pull drain timed out after %.1fs; abandoning", PENDING_PULL_DRAIN_TIMEOUT)
    except _asyncio.CancelledError:
        if _asyncio.current_task().cancelling():
            raise
        log.debug("shielded pull cancelled", exc_info=True)
    except Exception:
        log.debug("shielded pull raised during drain", exc_info=True)
