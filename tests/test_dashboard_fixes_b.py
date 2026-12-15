"""Partition B fixes: chat WS/sessions/runtime/providers/discovery/store."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from _chat_helpers import signed_in_client  # noqa: E402

from dashboard.api.services.chat import cache as disc_cache  # noqa: E402
from dashboard.api.services.chat import discovery, events as ev  # noqa: E402
from dashboard.api.services.chat import providers, runtime as rt  # noqa: E402


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


@pytest.fixture()
def authed(store_env):
    return signed_in_client("pw-FixesB-Test123!", step_up=True)


# ---------------------------------------------------------------- adoption
def test_concurrent_adopt_same_row(store_env):
    results, errors = [], []

    def adopt():
        try:
            results.append(store_env.adopt_session(
                "claude", "t", "/tmp", owner="alice", agent_ref="ref-1"))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=adopt) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len({r["id"] for r in results}) == 1
    assert len(store_env.list_sessions(owner="alice")) == 1
    with pytest.raises(PermissionError):
        store_env.adopt_session("claude", "t", "/tmp", owner="bob",
                                agent_ref="ref-1")


def test_max_active_counts_active_only(store_env):
    a = store_env.create_session("claude", owner="alice", max_active=1)
    # Idle history does not fill the cap.
    store_env.create_session("claude", owner="alice", max_active=1)
    store_env.update_session(a["id"], status="active")
    with pytest.raises(ValueError):
        store_env.create_session("claude", owner="alice", max_active=1)


def test_ownerless_alignment_fail_closed(store_env):
    s = store_env.create_session("claude")  # ownerless
    assert store_env.may_mutate(s["id"], "random-owner") is False
    assert store_env.owned_by(s["id"], "random-owner") is False
    assert store_env.may_mutate(s["id"], "") is False
    assert store_env.get_session(s["id"], owner="random-owner") is None
    assert store_env.delete_session(s["id"], owner="random-owner") is False


def test_no_orphan_children_after_delete(store_env):
    s = store_env.create_session("claude", owner="alice")
    assert store_env.delete_session(s["id"], owner="alice") is True
    store_env.add_message(s["id"], "assistant", "late turn output")
    store_env.add_event(s["id"], "error", text="late")
    assert store_env.list_messages(s["id"]) == []
    assert store_env.list_events(s["id"]) == []


def test_list_events_latest_and_notifications_pruned(store_env):
    s = store_env.create_session("claude", owner="alice")
    for i in range(10):
        store_env.add_event(s["id"], "raw", text=str(i))
    latest = store_env.list_events(s["id"], limit=3)
    assert [e["text"] for e in latest] == ["7", "8", "9"]
    for i in range(505):
        store_env.add_notification("done", f"n{i}")
    assert len(store_env.list_notifications(limit=200)) == 200
    from dashboard.api import db
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM chat_notification").fetchone()["n"]
    assert n <= 500


def test_dedupe_consecutive_tail(store_env):
    s = store_env.create_session("claude", owner="alice")
    for role, text in [("user", "yes"), ("assistant", "ok"),
                       ("user", "yes"), ("user", "yes")]:
        store_env.add_message(s["id"], role, text)
    assert store_env.dedupe_messages(s["id"]) == 1
    assert [m["content"] for m in store_env.list_messages(s["id"])] == [
        "yes", "ok", "yes"]


# ------------------------------------------------------------------- runtime
def test_delete_during_turn_waits_and_bars_new_turns(store_env):
    s = store_env.create_session("claude", owner="alice")

    async def go():
        assert await rt.try_begin(s["id"]) is True
        rt.mark_deleting(s["id"])
        try:
            assert await rt.try_begin(s["id"]) is False

            async def finish():
                await asyncio.sleep(0.15)
                rt.release(s["id"])

            task = asyncio.create_task(finish())
            assert await rt.cancel_and_wait(s["id"], timeout=5) is True
            await task
        finally:
            rt.clear_deleting(s["id"])
            await rt.forget(s["id"])

    asyncio.run(go())


def test_process_tree_killed_on_close(store_env, tmp_path):
    pid_file = tmp_path / "child.pid"
    script = (f"import subprocess,time,pathlib;"
              f"p=subprocess.Popen(['sleep','30']);"
              f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid));"
              f"time.sleep(30)")

    async def go():
        sess = rt.Session("tree-test")
        sess.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, start_new_session=True,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        child = int(pid_file.read_text())
        await sess.close(permanent=True)
        assert sess._closed is True
        result = await sess.send("hi")
        assert result["ok"] is False
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("child process survived group kill")

    asyncio.run(go())


def test_prompt_too_long_rejected(store_env):
    s = store_env.create_session("claude", owner="alice")
    result = asyncio.run(rt.Session(s["id"]).send("x" * 100001))
    assert result["ok"] is False


# ------------------------------------------------------------------ providers
def test_argv_injection_refused(monkeypatch):
    monkeypatch.setattr(providers, "which", lambda n: f"/usr/bin/{n}")
    for agent in ("claude", "codex", "hermes"):
        assert providers.get(agent).argv(providers.Turn(
            prompt="hi", ref="--dangerously-skip-permissions")) is None
        assert providers.get(agent).argv(providers.Turn(
            prompt="hi", model="--mcp-config=/tmp/x")) is None
    cmd = providers.get("codex").argv(providers.Turn(prompt="-rf /"))
    assert cmd[cmd.index("--") + 1] == "-rf /"
    cmd = providers.get("hermes").argv(providers.Turn(prompt="-rf /"))
    assert "-q=-rf /" in cmd


def test_hermes_workspace_is_restricted(monkeypatch):
    # Legacy "workspace" normalises to ask: no --yolo, and NOT
    # --safe-mode (that disables all customisations incl. config —
    # it was never a permission mode). Restriction comes from the
    # per-mode HERMES_HOME overlay approvals.mode=manual.
    monkeypatch.setattr(providers, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(providers, "permission_mode", lambda: "workspace")
    cmd = providers.get("hermes").argv(providers.Turn(prompt="hi"))
    assert "--yolo" not in cmd and "--safe-mode" not in cmd
    assert "--format" not in cmd and "--in" not in cmd


def test_child_env_widened_strip(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("MY_PASSWORD", "x")
    monkeypatch.setenv("MY_PRIVATE_KEY", "x")
    monkeypatch.setenv("SESSION_COOKIE", "x")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8788")
    env = providers.child_env("claude")
    for key in ("DATABASE_URL", "MY_PASSWORD", "MY_PRIVATE_KEY",
                "SESSION_COOKIE"):
        assert key not in env
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8788"


# --------------------------------------------------------------------- events
def test_hub_seq_order_and_byte_bound():
    async def go():
        hub = ev.EventHub()
        client = ev.Client()
        hub.register(client)
        await hub.subscribe(client, "s1")
        for i in range(50):
            hub.publish("s1", {"t": "text_delta", "delta": str(i)})
        seqs = []
        while not client.queue.empty():
            frame = client.queue.get_nowait()
            if frame.get("seq"):
                seqs.append(frame["seq"])
        assert seqs == sorted(seqs) and len(seqs) == 50
        # Byte bound: huge frames trigger resync instead of unbounded queue.
        for _ in range(20):
            client.offer({"t": "terminal_output", "data": "x" * 1_000_000})
        assert client.queue.queued_bytes <= ev.CLIENT_QUEUE_MAX_BYTES
        hub.unregister(client)
        assert client not in hub.clients

    asyncio.run(go())


def test_hub_ring_eviction(monkeypatch):
    monkeypatch.setattr(ev, "MAX_STREAMS", 4)
    hub = ev.EventHub()
    for i in range(10):
        hub.publish(f"s{i}", {"t": "status"})
    assert len(hub._rings) <= 4


# ------------------------------------------------------------------ discovery
def test_discovery_head_tail_and_validation(tmp_path, monkeypatch):
    proj = tmp_path / ".claude" / "projects" / "-root-atlas"
    proj.mkdir(parents=True)
    lines = [json.dumps({"type": "user", "sessionId": "s1",
                         "timestamp": "2026-01-01T00:00:00Z",
                         "cwd": "/root/atlas",
                         "message": {"role": "user", "content": "hello title"}})]
    lines += [json.dumps({"type": "system", "pad": "x" * 5000})
              for _ in range(2000)]  # ~10MB body: must not be fully scanned
    lines.append(json.dumps({"type": "assistant",
                             "timestamp": "2026-06-01T00:00:00Z",
                             "message": {"role": "assistant",
                                         "content": "done"}}))
    (proj / "s1.jsonl").write_text("\n".join(lines))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    found = discovery.discover("claude")
    assert [f["id"] for f in found] == ["s1"]
    assert found[0]["title"] == "hello title"
    assert found[0]["updated_at"] > 1700000000
    assert discovery.discover("bogus") == []
    assert discovery.read_history("claude", "../etc/passwd") == []
    assert discovery.read_history("bogus", "s1") == []


def test_cache_single_flight_and_bound():
    disc_cache.invalidate()
    calls = []

    def scan(agent, limit):
        calls.append(agent)
        time.sleep(0.1)
        return [{"id": "x"}], ""

    threads = [threading.Thread(
        target=lambda: disc_cache.scan_once("claude", 10, scan))
        for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    for i in range(50):
        disc_cache.put("codex", i + 1, [], "")
    assert len(disc_cache._cache) <= disc_cache.MAX_ENTRIES
    disc_cache.invalidate()


# ------------------------------------------------------------------------- WS
def test_ws_malformed_frames_and_teardown_unregister(authed):
    from dashboard.api.services.chat.events import hub

    with authed.websocket_connect("/api/chat/ws") as ws:
        ws.send_text(json.dumps(["not", "a", "dict"]))
        ws.send_text(json.dumps({"t": "subscribe", "sid": 123, "after": "x"}))
        ws.send_text(json.dumps({"t": "terminal_resize", "tid": "x",
                                 "cols": "wide", "rows": None}))
        ws.send_text(json.dumps({"t": "terminal_input", "tid": "x",
                                 "data": 42}))
        ws.send_text(json.dumps({"t": "subscribe", "sid": "s",
                                 "after": 10**30}))
        ws.send_text(json.dumps({"t": "ping"}))
        assert json.loads(ws.receive_text()) == {"t": "pong"}
    for _ in range(50):
        if not hub.clients:
            break
        time.sleep(0.05)
    assert hub.clients == set()


def test_settings_validation(authed, store_env):
    r = authed.post("/api/chat/settings",
                    json={"values": {"chat_max_active": "abc"}})
    assert r.status_code == 400
    r = authed.post("/api/chat/settings",
                    json={"values": {"chat_max_active": "9999"}})
    assert r.status_code == 200
    assert r.json()["settings"]["chat_max_active"] == "64"
    r = authed.post("/api/chat/settings",
                    json={"values": {"terminal_max": "-5"}})
    assert r.json()["settings"]["terminal_max"] == "0"
    r = authed.post("/api/chat/settings",
                    json={"values": {"notifications_enabled": "maybe"}})
    assert r.status_code == 400
    r = authed.post("/api/chat/settings",
                    json={"values": {"chat_default_agent": "bogus"}})
    assert r.status_code == 400
