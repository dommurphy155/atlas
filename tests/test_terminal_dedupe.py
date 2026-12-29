"""Terminal duplicate-echo regression: reconnect/duplicate subscribe must
not replay already-rendered scrollback into a live pane."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

from api.services.chat.events import Client, EventHub  # noqa: E402


def _drain(client):
    frames = []
    while not client.queue.empty():
        frames.append(client.queue.get_nowait())
    return frames


def test_duplicate_subscribe_same_socket_no_second_snapshot():
    hub = EventHub()
    client = Client()
    hub.register(client)
    asyncio.run(hub.subscribe(client, "t1", after=0, is_terminal=True))
    hub.publish_terminal_bytes("t1", "pwd\r\n/home\r\n")
    asyncio.run(hub.subscribe(client, "t1", after=0, is_terminal=True))
    frames = _drain(client)
    assert [f["data"] for f in frames] == ["pwd\r\n/home\r\n"]


def test_reconnect_resumes_from_cursor_only_tail():
    hub = EventHub()
    c1 = Client()
    hub.register(c1)
    asyncio.run(hub.subscribe(c1, "t1", after=0, is_terminal=True))
    hub.publish_terminal_bytes("t1", "pwd\r\n/home\r\n")
    live = _drain(c1)[0]
    cursor = live["seq"]
    hub.unregister(c1)
    hub.publish_terminal_bytes("t1", "cd scripts\r\n")
    c2 = Client()
    hub.register(c2)
    asyncio.run(hub.subscribe(c2, "t1", after=cursor, is_terminal=True))
    frames = _drain(c2)
    assert len(frames) == 1
    assert frames[0]["data"] == "cd scripts\r\n"
    assert frames[0]["offset"] == cursor
    assert frames[0]["snapshot"] is True


def test_fresh_subscribe_snapshot_carries_offset_seq():
    hub = EventHub()
    hub.publish_terminal_bytes("t1", "hello ")
    hub.publish_terminal_bytes("t1", "world")
    client = Client()
    hub.register(client)
    asyncio.run(hub.subscribe(client, "t1", after=0, is_terminal=True))
    frames = _drain(client)
    assert frames[0]["data"] == "hello world"
    assert frames[0]["offset"] == 0
    assert frames[0]["seq"] == len("hello world")


def test_stale_cursor_beyond_end_gets_full_snapshot():
    hub = EventHub()
    hub.publish_terminal_bytes("t1", "new epoch")
    client = Client()
    hub.register(client)
    asyncio.run(hub.subscribe(client, "t1", after=99999, is_terminal=True))
    frames = _drain(client)
    assert frames[0]["data"] == "new epoch"
    assert frames[0]["seq"] == len("new epoch")
