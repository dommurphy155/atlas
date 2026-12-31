import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from api.services.chat import runtime, store

def test_enqueue_and_drain_fifo(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
    # store uses its own db path resolution; just exercise queue mechanics
    # with send stubbed and message persistence stubbed.
    sent = []
    monkeypatch.setattr(store, "add_message",
                        lambda sid, role, content, turn_id="": {"id": f"m-{content}"})
    async def fake_send(sid, prompt, attachments=None, **kw):
        sent.append((prompt, kw.get("reuse_message_id")))
        return {"ok": True}
    monkeypatch.setattr(runtime, "send", fake_send)
    runtime._turn_queues.pop("s1", None)
    async def run():
        assert await runtime.enqueue_turn("s1", "first") == 1
        assert await runtime.enqueue_turn("s1", "second") == 2
        assert runtime.queued_count("s1") == 2
        await runtime.drain_queue("s1")
        assert runtime.queued_count("s1") == 0
    asyncio.run(run())
    assert sent == [("first", "m-first"), ("second", "m-second")]
