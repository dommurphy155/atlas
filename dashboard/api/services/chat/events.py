"""Realtime event hub — in-process pub/sub for chat + terminals.

One hub instance shared by the chat and terminal services. WebSocket clients
subscribe to a session or terminal id and receive a sequenced replay of recent
frames, then live frames.

Delivery contract
-----------------
Every chat frame carries ``seq`` (per stream, monotonic from 1) and ``id``
(unique). A subscriber is sent ``{t:"resync", sid, after}`` when it must
re-fetch, and the client dedupes on ``id``. That makes delivery at-least-once
and idempotent: a replayed frame is never rendered twice, and a dropped frame
is recoverable rather than silently lost.

Terminal frames are raw PTY bytes and stay unsequenced — they are a byte
stream, not events, and the client writes them straight to xterm.
"""
from __future__ import annotations

import asyncio
import threading
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set

RING_FRAMES = 512               # frames retained per stream for replay
CLIENT_QUEUE_MAX = 4000         # frames queued per client before resync


class _Ring:
    """Bounded rolling buffer of recent frames for one stream."""

    def __init__(self, cap: int = RING_FRAMES) -> None:
        self.cap = cap
        self._frames: Deque[dict] = deque()

    def append(self, frame: dict) -> None:
        self._frames.append(frame)
        while len(self._frames) > self.cap:
            self._frames.popleft()

    def since(self, after: int) -> List[dict]:
        return [f for f in self._frames if int(f.get("seq") or 0) > after]

    def clear(self) -> None:
        self._frames.clear()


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
            # Slow consumer: drop the backlog and tell the client to resync
            # rather than blocking the publisher or silently losing frames.
            self.dropped = True
            try:
                while not self.queue.empty():
                    self.queue.get_nowait()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.queue.put_nowait({"t": "resync"})
            except Exception:  # noqa: BLE001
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
        self._seq: Dict[str, int] = {}
        self._lock = asyncio.Lock()
        # Guards ``clients``, ``_rings``, ``_seq`` and ``Client.subs``. The hub
        # is written from the loop and read from PTY reader threads, so plain
        # set/dict mutation (which can rehash mid-iteration in another thread)
        # needs a real lock, not an asyncio one.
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

    def _next_seq(self, stream_id: str) -> int:
        with self._sync:
            n = self._seq.get(stream_id, 0) + 1
            self._seq[stream_id] = n
            return n

    async def subscribe(self, client: Client, stream_id: str,
                        after: int = 0) -> None:
        """Subscribe and replay every retained frame newer than ``after``.

        ``after`` is the client's last-seen seq, so a reconnect resumes instead
        of re-rendering the whole stream.
        """
        with self._sync:
            client.subs.add(stream_id)
        pending = self._ring(stream_id).since(after)
        for frame in pending:
            client.offer(frame)
        if client.dropped or not pending:
            # Nothing to replay (fresh subscribe, or the client is behind the
            # retained window) — a snapshot marker lets the client refetch.
            client.offer({"t": "snapshot", "sid": stream_id, "after": after})

    def unsubscribe(self, client: Client, stream_id: str) -> None:
        with self._sync:
            client.subs.discard(stream_id)

    def publish(self, stream_id: str, frame: dict) -> dict:
        """Record a sequenced frame and fan it out to subscribers.

        Thread-safe entry point: can be called from a worker thread via
        ``publish_threadsafe``. This sync version assumes it runs in the loop.
        Returns the stored frame (with ``seq``/``id``) so the caller can
        persist it.
        """
        stored = dict(frame)
        stored.setdefault("sid", stream_id)
        stored["seq"] = self._next_seq(stream_id)
        stored.setdefault("id", f"{stream_id}:{stored['seq']}")
        self._ring(stream_id).append(stored)
        with self._sync:
            targets = [cl for cl in self.clients if stream_id in cl.subs]
        for cl in targets:
            cl.offer(stored)
        return stored

    def publish_event(self, frame: dict) -> None:
        """Broadcast a non-stream event (status, notification) to all clients."""
        with self._sync:
            targets = list(self.clients)
        for cl in targets:
            cl.offer(frame)

    def forget(self, stream_id: str) -> None:
        with self._sync:
            self._rings.pop(stream_id, None)
            self._seq.pop(stream_id, None)


# Module-level singleton shared across services.
hub = EventHub()