"""Realtime event hub — in-process pub/sub for chat + terminals.

One hub instance shared by the chat and terminal services. WebSocket clients
subscribe to a session or terminal id and receive a ring-buffer snapshot then
live deltas. Slow clients are dropped to a ``resync`` marker rather than
blocking the publisher (bounded memory).
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set

RING_BYTES = 64 * 1024          # per-session/terminal recent-output buffer
CLIENT_QUEUE_MAX = 2000         # frames queued per client before resync


class _Ring:
    """Byte-bounded rolling buffer of recent output frames for one stream."""

    def __init__(self, cap: int = RING_BYTES) -> None:
        self.cap = cap
        self._chunks: Deque[str] = deque()
        self._size = 0

    def append(self, text: str) -> None:
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self.cap and self._chunks:
            self._size -= len(self._chunks.popleft())

    def snapshot(self) -> str:
        return "".join(self._chunks)

    def clear(self) -> None:
        self._chunks.clear()
        self._size = 0


class Client:
    """One connected WebSocket subscriber."""

    def __init__(self) -> None:
        self.queue: "asyncio.Queue[Optional[dict]]" = asyncio.Queue(CLIENT_QUEUE_MAX)
        self.subs: Set[str] = set()      # session/terminal ids subscribed
        self.dropped = False
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def offer(self, frame: dict) -> None:
        try:
            self.queue.put_nowait(frame)
        except asyncio.QueueFull:
            # Slow consumer: ask the client to resync from a snapshot instead of
            # silently stalling the whole hub.
            self.dropped = True
            try:
                while not self.queue.empty():
                    self.queue.get_nowait()
            except Exception:
                pass
            try:
                self.queue.put_nowait({"t": "resync"})
            except Exception:
                pass

    def close(self) -> None:
        """Terminate the sender loop by queueing the stop sentinel.

        Safe from any thread: the sentinel is queued on the client's own loop, so
        a hub torn down from a worker thread doesn't silently leave a sender
        coroutine (and its WebSocket) alive.
        """
        def _put() -> None:
            try:
                self.queue.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(_put)
        except RuntimeError:
            pass  # loop closed


class EventHub:
    def __init__(self) -> None:
        self.clients: Set[Client] = set()
        self._rings: Dict[str, _Ring] = {}
        self._lock = asyncio.Lock()
        # Guards ``clients``, ``_rings`` and ``Client.subs``. The hub is written
        # from the loop and read from PTY reader threads, so plain set/dict
        # mutation (which can rehash mid-iteration in another thread) needs a
        # real lock, not an asyncio one.
        self._sync = threading.Lock()

    def register(self, client: Client) -> None:
        try:
            client.loop = asyncio.get_running_loop()
        except RuntimeError:
            client.loop = None
        with self._sync:
            self.clients.add(client)

    def unregister(self, client: Client) -> None:
        with self._sync:
            self.clients.discard(client)
            client.subs.clear()
        client.close()

    def _ring(self, stream_id: str) -> _Ring:
        with self._sync:
            r = self._rings.get(stream_id)
            if r is None:
                r = _Ring()
                self._rings[stream_id] = r
            return r

    async def subscribe(self, client: Client, stream_id: str) -> None:
        with self._sync:
            client.subs.add(stream_id)
        snap = self._ring(stream_id).snapshot()
        if snap:
            # Replay recent output so a (re)connecting client isn't blank.
            client.offer({"t": "snapshot", "sid": stream_id, "data": snap})

    def unsubscribe(self, client: Client, stream_id: str) -> None:
        with self._sync:
            client.subs.discard(stream_id)

    def publish(self, stream_id: str, frame: dict) -> None:
        """Record to the ring buffer and fan out to subscribers.

        Thread-safe entry point: can be called from a worker thread via
        ``publish_threadsafe``. This sync version assumes it runs in the loop.
        """
        data = frame.get("delta") or frame.get("data") or ""
        if data:
            self._ring(stream_id).append(data)
        with self._sync:
            targets = [cl for cl in self.clients if stream_id in cl.subs]
        for cl in targets:
            cl.offer(frame)

    def publish_event(self, frame: dict) -> None:
        """Broadcast a non-stream event (status, notification) to all clients."""
        with self._sync:
            targets = list(self.clients)
        for cl in targets:
            cl.offer(frame)

    def forget(self, stream_id: str) -> None:
        with self._sync:
            self._rings.pop(stream_id, None)


# Module-level singleton shared across services.
hub = EventHub()
