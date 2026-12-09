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

    def oldest_seq(self) -> int:
        """Seq of the oldest retained frame (0 when empty)."""
        if not self._frames:
            return 0
        return int(self._frames[0].get("seq") or 0)

    def clear(self) -> None:
        self._frames.clear()


class ByteRing:
    """Bounded text buffer for one terminal's raw PTY output.

    Terminal bytes are a byte stream, not chat events: they get NO seq on
    the wire (the client writes them straight to xterm), but the hub keeps
    the last N chunks so a (re)subscribe can replay recent output. Replay
    is explicit via :meth:`snapshot` — a remounted pane always asks for a
    fresh snapshot instead of resuming from a stale cursor.
    """

    def __init__(self, cap: int = 256, max_chars: int = 256_000) -> None:
        self.cap = cap
        self.max_chars = max_chars
        self._chunks: Deque[str] = deque()
        self._chars = 0

    def append(self, text: str) -> None:
        if not text:
            return
        self._chunks.append(text)
        self._chars += len(text)
        while len(self._chunks) > self.cap or self._chars > self.max_chars:
            if not self._chunks:
                break
            self._chars -= len(self._chunks.popleft())

    def snapshot(self) -> str:
        return "".join(self._chunks)

    def clear(self) -> None:
        self._chunks.clear()
        self._chars = 0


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
        self.clients: Set[Client] = set()
        self._rings: Dict[str, _Ring] = {}
        self._byte_rings: Dict[str, ByteRing] = {}
        self._seq: Dict[str, int] = {}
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

        ``after`` is the client's last-seen seq, so a reconnect resumes instead
        of re-rendering the whole stream. ``is_terminal`` is supplied by the
        router (the only place that knows): terminals replay raw bytes and
        never get a REST snapshot marker; sessions replay sequenced frames
        and get the marker when behind. (Guessing kind from ring existence
        blanked remounted terminals AND broke empty-session snapshots.)
        """
        with self._sync:
            if is_terminal and stream_id not in self._byte_rings:
                self._byte_rings[stream_id] = ByteRing()
            # Subscribe and snapshot under the SAME lock hold as
            # publish_terminal_bytes: live bytes can neither slip in before
            # the snapshot (duplicated on replay) nor after it was taken
            # but before registration (lost). Previously the snapshot was
            # read outside the lock - the tab-switch blank/dupe race.
            client.subs.add(stream_id)
            if stream_id == "__topics__":
                # Virtual topic stream: interest-only registration. No
                # ring, no replay, no snapshot marker.
                return
            if is_terminal:
                snap = self._byte_rings[stream_id].snapshot()
                if snap:
                    client.offer({"t": "terminal_output", "tid": stream_id,
                                  "sid": stream_id, "data": snap})
                return
        ring = self._ring(stream_id)
        pending = ring.since(after)
        # Replay gap (Stage 4.1): if the client's cursor fell behind the
        # retained ring window, `since` would silently return a partial
        # tail and the client would render a transcript with a hole in
        # the middle. Offer a resync instead so it refetches the
        # persisted transcript and resumes from a known-good seq.
        behind_window = after > 0 and ring.oldest_seq() > after + 1
        if behind_window:
            client.offer({"t": "resync", "sid": stream_id, "after": after})
            client.offer({"t": "snapshot", "sid": stream_id, "after": after})
            return
        for frame in pending:
            client.offer(frame)
        if client.dropped or not pending:
            # Nothing to replay (fresh subscribe, or the client is behind the
            # retained window) — a snapshot marker lets the client refetch.
            client.offer({"t": "snapshot", "sid": stream_id, "after": after})

    def unsubscribe(self, client: Client, stream_id: str) -> None:
        with self._sync:
            client.subs.discard(stream_id)
            # Byte rings intentionally SURVIVE unsubscribe: a remounted pane
            # replays scrollback from the ring. Ring lifetime is bounded by
            # kill()/forget() (terminal close) - evicting here blanked
            # remounted terminals (evaluator-confirmed).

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

    # -- Topic channel (dashboard-wide push: /live diffs, log lines) -----
    # Same fan-out as publish_event, but frames carry a ``topic`` the
    # client routes on. Additive: existing publish_event consumers are
    # unaffected, and REST/polling remains the authority + fallback.
    def publish_topic(self, topic: str, payload: dict) -> None:
        """Fan a dashboard topic frame out to topic subscribers only.

        Clients declare interest by subscribing to the virtual stream
        ``__topics__`` (see useLiveSocket). Chat clients never receive
        topic frames they did not ask for.
        """
        frame = {"t": "topic", "topic": topic, "data": payload}
        with self._sync:
            targets = [cl for cl in self.clients if "__topics__" in cl.subs]
        for cl in targets:
            cl.offer(frame)

    def publish_event(self, frame: dict) -> None:
        """Broadcast a non-stream event (notification) to all clients.

        Status/error frames that belong to ONE stream must NOT use this:
        use :meth:`publish_stream_event` so they are sequenced into that
        stream's ring and replayed to late/reconnecting subscribers.
        """
        with self._sync:
            targets = list(self.clients)
        for cl in targets:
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
        unsequenced ``terminal_output`` frames to subscribers."""
        with self._sync:
            ring = self._byte_rings.get(tid)
            if ring is None:
                ring = ByteRing()
                self._byte_rings[tid] = ring
            ring.append(text)
            targets = [cl for cl in self.clients if tid in cl.subs]
        frame = {"t": "terminal_output", "tid": tid, "sid": tid, "data": text}
        for cl in targets:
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