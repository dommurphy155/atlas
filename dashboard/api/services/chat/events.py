"""Realtime event hub — in-process pub/sub for chat + terminals.

One hub instance shared by the chat and terminal services. WebSocket clients
subscribe to a session or terminal id and receive a ring-buffer snapshot then
live deltas. Slow clients are dropped to a ``resync`` marker rather than
blocking the publisher (bounded memory).
"""
from __future__ import annotations

import asyncio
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


class EventHub:
    def __init__(self) -> None:
        self.clients: Set[Client] = set()
        self._rings: Dict[str, _Ring] = {}
        self._lock = asyncio.Lock()

    def register(self, client: Client) -> None:
        self.clients.add(client)

    def unregister(self, client: Client) -> None:
        self.clients.discard(client)

    def _ring(self, stream_id: str) -> _Ring:
        r = self._rings.get(stream_id)
        if r is None:
            r = _Ring()
            self._rings[stream_id] = r
        return r

    async def subscribe(self, client: Client, stream_id: str) -> None:
        client.subs.add(stream_id)
        snap = self._ring(stream_id).snapshot()
        if snap:
            # Replay recent output so a (re)connecting client isn't blank.
            client.offer({"t": "snapshot", "sid": stream_id, "data": snap})

    def unsubscribe(self, client: Client, stream_id: str) -> None:
        client.subs.discard(stream_id)

    def publish(self, stream_id: str, frame: dict) -> None:
        """Record to the ring buffer and fan out to subscribers.

        Thread-safe entry point: can be called from a worker thread via
        ``publish_threadsafe``. This sync version assumes it runs in the loop.
        """
        data = frame.get("delta") or frame.get("data") or ""
        if data:
            self._ring(stream_id).append(data)
        for cl in list(self.clients):
            if stream_id in cl.subs:
                cl.offer(frame)

    def publish_event(self, frame: dict) -> None:
        """Broadcast a non-stream event (status, notification) to all clients."""
        for cl in list(self.clients):
            cl.offer(frame)

    def forget(self, stream_id: str) -> None:
        self._rings.pop(stream_id, None)


# Module-level singleton shared across services.
hub = EventHub()
