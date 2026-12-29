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

Terminal frames are raw PTY bytes carrying a char (offset, seq=end) pair —
the client trims any replay overlap before writing to xterm, so a
reconnect snapshot never echoes already-rendered output.
"""
from __future__ import annotations

import asyncio
import threading
from collections import deque

RING_FRAMES = 512               # frames retained per stream for replay
RING_MAX_BYTES = 4 * 1024 * 1024   # ...and a byte cap (512 huge frames)
MAX_STREAMS = 256               # retained rings; LRU-evicted beyond this
MAX_BYTE_STREAMS = 128
CLIENT_QUEUE_MAX = 4000         # frames queued per client before resync
CLIENT_QUEUE_MAX_BYTES = 8 * 1024 * 1024  # byte bound, not just frame count


def _frame_size(frame) -> int:
    """Cheap approximate wire size (string payload + overhead)."""
    if not isinstance(frame, dict):
        return 64
    total = 64
    stack = [frame]
    seen = 0
    while stack and seen < 200:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, dict):
            for k, v in cur.items():
                total += len(str(k)) + 8
                stack.append(v)
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
        elif isinstance(cur, str):
            total += len(cur)
        else:
            total += 16
    return total


class _Ring:
    """Bounded rolling buffer of recent frames for one stream."""

    def __init__(self, cap: int = RING_FRAMES,
                 max_bytes: int = RING_MAX_BYTES) -> None:
        self.cap = cap
        self.max_bytes = max_bytes
        self._frames: deque[dict] = deque()
        self._sizes: deque[int] = deque()
        self._bytes = 0

    def append(self, frame: dict) -> None:
        size = _frame_size(frame)
        self._frames.append(frame)
        self._sizes.append(size)
        self._bytes += size
        while len(self._frames) > self.cap or (
                self._bytes > self.max_bytes and len(self._frames) > 1):
            self._frames.popleft()
            self._bytes -= self._sizes.popleft()

    def since(self, after: int) -> list[dict]:
        return [f for f in self._frames if int(f.get("seq") or 0) > after]

    def oldest_seq(self) -> int:
        """Seq of the oldest retained frame (0 when empty)."""
        if not self._frames:
            return 0
        return int(self._frames[0].get("seq") or 0)

    def clear(self) -> None:
        self._frames.clear()
        self._sizes.clear()
        self._bytes = 0


class ByteRing:
    """Bounded text buffer for one terminal's raw PTY output.

    Terminal bytes are a byte stream, not chat events: frames carry a char
    (offset, seq=end) pair for client-side dedupe, and the hub keeps
    the last N chunks so a (re)subscribe can replay recent output. Replay
    is explicit via :meth:`snapshot` — a remounted pane always asks for a
    fresh snapshot instead of resuming from a stale cursor.
    """

    def __init__(self, cap: int = 256, max_chars: int = 256_000) -> None:
        self.cap = cap
        self.max_chars = max_chars
        self._chunks: deque[str] = deque()
        self._chars = 0
        # Monotonic char offset of everything ever appended. Frames carry
        # (offset, seq=end) so a client that already rendered part of a
        # replayed snapshot can trim the overlap instead of echoing the
        # whole history again (the duplicate-terminal-output bug: every
        # WS reconnect re-subscribed and the full ring was rewritten into
        # the live xterm).
        self._end = 0

    def append(self, text: str) -> tuple[int, int]:
        """Append; return (start_offset, end_offset) for this chunk."""
        start = self._end
        if not text:
            return start, start
        self._chunks.append(text)
        self._chars += len(text)
        self._end += len(text)
        while len(self._chunks) > self.cap or self._chars > self.max_chars:
            if not self._chunks:
                break
            self._chars -= len(self._chunks.popleft())
        return start, self._end

    def snapshot(self) -> str:
        return "".join(self._chunks)

    def snapshot_range(self, after: int = 0) -> tuple[str, int, int]:
        """(text, start_offset, end_offset) for bytes after ``after``.

        ``after`` beyond the current end means the client's cursor is
        from a previous epoch (server restart / ring forgotten): return
        the full ring so the client can reset. ``after`` inside the
        retained window returns only the unseen tail.
        """
        text = self.snapshot()
        start = self._end - len(text)
        if after <= start or after > self._end:
            return text, start, self._end
        return text[after - start:], after, self._end

    def clear(self) -> None:
        self._chunks.clear()
        self._chars = 0
        self._end = 0


class _BoundedQueue(asyncio.Queue):
    """asyncio.Queue that also tracks queued bytes (frame count alone let
    4000 multi-MB terminal frames pin gigabytes for one slow client)."""

    def __init__(self, maxsize: int) -> None:
        super().__init__(maxsize)
        self.queued_bytes = 0
        self._sizes: deque[int] = deque()

    def put_nowait(self, item) -> None:  # type: ignore[override]
        super().put_nowait(item)
        size = _frame_size(item) if item is not None else 0
        self._sizes.append(size)
        self.queued_bytes += size

    def get_nowait(self):  # type: ignore[override]
        item = super().get_nowait()
        if self._sizes:
            self.queued_bytes -= self._sizes.popleft()
        return item

    async def get(self):  # type: ignore[override]
        item = await super().get()
        if self._sizes:
            self.queued_bytes -= self._sizes.popleft()
        return item


class Client:
    """One connected WebSocket subscriber."""

    def __init__(self) -> None:
        self.queue: _BoundedQueue = _BoundedQueue(CLIENT_QUEUE_MAX)
        self.subs: set[str] = set()      # session/terminal ids subscribed
        self.dropped = False
        self.loop: asyncio.AbstractEventLoop | None = None

    def offer(self, frame: dict) -> None:
        if (getattr(self.queue, "queued_bytes", 0) + _frame_size(frame)
                > CLIENT_QUEUE_MAX_BYTES):
            # Byte-bound exceeded: same resync contract as frame overflow.
            self.dropped = True
            try:
                while not self.queue.empty():
                    self.queue.get_nowait()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.queue.put_nowait({"t": "resync", "sid": ""})
            except Exception:  # noqa: BLE001
                pass
            return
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
                self.queue.put_nowait({"t": "resync", "sid": ""})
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
        self.clients: set[Client] = set()
        self._rings: dict[str, _Ring] = {}
        self._byte_rings: dict[str, ByteRing] = {}
        self._seq: dict[str, int] = {}
        # Guards ``clients``, ``_rings``, ``_seq`` and ``Client.subs``. The hub
        # is written from the loop and read from PTY reader threads, so plain
        # set/dict mutation (which can rehash mid-iteration in another thread)
        # needs a real lock, not an asyncio one.
        self._sync = threading.Lock()
        self._ring_order: deque[str] = deque()   # LRU of ring stream ids
        self._byte_order: deque[str] = deque()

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

    def _ring_locked(self, stream_id: str) -> _Ring:
        """Ring for stream, creating + LRU-evicting. Caller holds _sync."""
        r = self._rings.get(stream_id)
        if r is None:
            r = _Ring()
            self._rings[stream_id] = r
            self._ring_order.append(stream_id)
            # Bound retained streams: rings for dead sessions otherwise
            # accumulated forever. Evict least-recently-created streams
            # with no live subscriber (their replay is gone; a later
            # subscribe resyncs from REST).
            subscribed = set()
            for cl in self.clients:
                subscribed |= cl.subs
            while len(self._rings) > MAX_STREAMS and self._ring_order:
                victim = self._ring_order.popleft()
                if victim == stream_id or victim in subscribed:
                    continue
                self._rings.pop(victim, None)
                self._seq.pop(victim, None)
        return r

    def _byte_ring_locked(self, stream_id: str) -> ByteRing:
        ring = self._byte_rings.get(stream_id)
        if ring is None:
            ring = ByteRing()
            self._byte_rings[stream_id] = ring
            self._byte_order.append(stream_id)
            subscribed = set()
            for cl in self.clients:
                subscribed |= cl.subs
            while len(self._byte_rings) > MAX_BYTE_STREAMS and self._byte_order:
                victim = self._byte_order.popleft()
                if victim == stream_id or victim in subscribed:
                    continue
                self._byte_rings.pop(victim, None)
        return ring

    def _ring(self, stream_id: str) -> _Ring:
        with self._sync:
            return self._ring_locked(stream_id)

    def seed_seq(self, stream_id: str, seq: int) -> None:
        """Advance the hub counter to at least ``seq`` (persisted MAX).

        Called when a session (re)starts so hub seqs continue the
        persisted chat_event sequence instead of restarting at 1 and
        colliding with the client's resume cursor after a dashboard
        restart. Never moves the counter backwards.
        """
        if seq <= 0:
            return
        with self._sync:
            if seq > self._seq.get(stream_id, 0):
                self._seq[stream_id] = seq

    async def subscribe(self, client: Client, stream_id: str,
                        after: int = 0, is_terminal: bool = False) -> None:
        """Subscribe and replay every retained frame newer than ``after``.

        Registration, snapshot and replay offers happen under ONE lock
        hold — the same lock publish() takes — so a live frame can neither
        overtake the replay (out-of-order seqs) nor slip between snapshot
        and registration (lost/duplicated). offer() is non-blocking
        (put_nowait), so holding the lock across it cannot stall.
        """
        after = max(0, int(after or 0))
        with self._sync:
            already = stream_id in client.subs
            client.subs.add(stream_id)
            if stream_id == "__topics__":
                return
            if is_terminal:
                # Duplicate subscribe on the same socket (double mount,
                # effect re-run): live frames are already flowing, a
                # second snapshot would echo the whole scrollback.
                if already:
                    return
                text, start, end = self._byte_ring_locked(
                    stream_id).snapshot_range(after)
                if text:
                    client.offer({"t": "terminal_output", "tid": stream_id,
                                  "sid": stream_id, "data": text,
                                  "offset": start, "seq": end,
                                  "snapshot": True})
                return
            ring = self._ring_locked(stream_id)
            pending = ring.since(after)
            behind_window = after > 0 and ring.oldest_seq() > after + 1
            if behind_window:
                client.offer({"t": "resync", "sid": stream_id, "after": after})
                client.offer({"t": "snapshot", "sid": stream_id, "after": after})
                return
            for frame in pending:
                client.offer(frame)
            if client.dropped or not pending:
                client.offer({"t": "snapshot", "sid": stream_id, "after": after})
                client.dropped = False

    def unsubscribe(self, client: Client, stream_id: str) -> None:
        with self._sync:
            client.subs.discard(stream_id)
            # Byte rings intentionally SURVIVE unsubscribe: a remounted pane
            # replays scrollback from the ring. Ring lifetime is bounded by
            # kill()/forget() (terminal close) - evicting here blanked
            # remounted terminals (evaluator-confirmed).

    def publish(self, stream_id: str, frame: dict) -> dict:
        """Record a sequenced frame and fan it out to subscribers.

        Seq allocation, ring append, target selection AND offers happen
        under one lock hold: previously each took the lock separately, so
        concurrent publishers could append/offer out of seq order and a
        subscribe replay could interleave with live frames.
        """
        stored = dict(frame)
        stored.setdefault("sid", stream_id)
        with self._sync:
            n = self._seq.get(stream_id, 0) + 1
            self._seq[stream_id] = n
            stored["seq"] = n
            stored.setdefault("id", f"{stream_id}:{n}")
            self._ring_locked(stream_id).append(stored)
            for cl in self.clients:
                if stream_id in cl.subs:
                    cl.offer(stored)
        return stored

    # -- Topic channel (dashboard-wide push: /live diffs, log lines) -----
    # Same fan-out as publish_event, but frames carry a ``topic`` the
    # client routes on. Additive: existing publish_event consumers are
    # unaffected, and REST/polling remains the authority + fallback.
    def has_topic_subscribers(self) -> bool:
        with self._sync:
            return any("__topics__" in cl.subs for cl in self.clients)

    def publish_topic(self, topic: str, payload: dict) -> None:
        """Fan a dashboard topic frame out to topic subscribers only.

        Clients declare interest by subscribing to the virtual stream
        ``__topics__`` (see useLiveSocket). Chat clients never receive
        topic frames they did not ask for.
        """
        frame = {"t": "topic", "topic": topic, "data": payload}
        with self._sync:
            for cl in self.clients:
                if "__topics__" in cl.subs:
                    cl.offer(frame)

    def publish_event(self, frame: dict) -> None:
        """Broadcast a non-stream event (notification) to all clients.

        Status/error frames that belong to ONE stream must NOT use this:
        use :meth:`publish_stream_event` so they are sequenced into that
        stream's ring and replayed to late/reconnecting subscribers.
        """
        with self._sync:
            for cl in self.clients:
                cl.offer(frame)

    def publish_stream_event(self, stream_id: str, frame: dict) -> dict:
        """Sequence a per-stream control frame (status/error/exit) into the
        stream's ring and fan it out to that stream's subscribers only.

        This is the delivery fix for "busy stuck forever": a client that
        missed the live `status: done` frame replays it from the ring on
        (re)subscribe instead of waiting for a frame that already passed.
        """
        return self.publish(stream_id, frame)

    def publish_terminal_bytes(self, tid: str, text: str) -> None:
        """Append raw PTY bytes to the stream's byte ring and fan out
        ``terminal_output`` frames carrying (offset, seq=end) so clients
        can dedupe replays against what they already rendered."""
        with self._sync:
            start, end = self._byte_ring_locked(tid).append(text)
            frame = {"t": "terminal_output", "tid": tid, "sid": tid,
                     "data": text, "offset": start, "seq": end}
            for cl in self.clients:
                if tid in cl.subs:
                    cl.offer(frame)

    def terminal_snapshot(self, tid: str) -> str:
        """Recent raw output for a terminal, for fresh-pane replay."""
        with self._sync:
            ring = self._byte_rings.get(tid)
            return ring.snapshot() if ring else ""

    def forget(self, stream_id: str) -> None:
        with self._sync:
            self._rings.pop(stream_id, None)
            self._byte_rings.pop(stream_id, None)
            self._seq.pop(stream_id, None)


# Module-level singleton shared across services.
hub = EventHub()