"""Lane B session-switch speed contracts.

Profiled on the real store (2026-12-31): SQL list query ~1ms, page
~5KB, but a discovery scan is 400-960ms and it sat synchronously on
the request path whenever the (agent, scan-limit) cache key missed —
first switch per agent after a restart, every load-more step, every
different page size. These tests pin the fixes: agent-keyed cache,
serve-the-index + background refresh, bounded lazy pagination,
incremental per-file meta cache, hermes head-id matching, and no
per-row settings reads.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from _chat_helpers import signed_in_client  # noqa: E402

PW = "pw-Long-Enough-1"


def _rows(n, agent="claude"):
    return [{"id": f"s{i}", "agent": agent, "title": f"t{i}", "cwd": "/x",
             "project": "", "resumable": True, "updated_at": 1000 + i}
            for i in range(n)]


@pytest.fixture(autouse=True)
def _clean_caches():
    from dashboard.api.services.chat import cache
    from dashboard.api.services.chat.discovery_pkg.common import (
        meta_cache_clear,
    )
    cache.invalidate()
    meta_cache_clear()
    yield
    cache.invalidate()
    meta_cache_clear()


# ---------------------------------------------------------------- cache
def test_cache_keyed_by_agent_not_scan_limit():
    from dashboard.api.services.chat import cache
    cache.put("claude", 80, _rows(80), "")
    # Every shallower page size is a hit (sidebar 15, operator 12,
    # load-more offsets) — the old keying missed on each of these.
    for limit in (1, 12, 15, 25, 80):
        hit = cache.get("claude", limit)
        assert hit is not None and len(hit[0]) == limit, limit
    # Deeper than the scan is the only miss.
    assert cache.get("claude", 100) is None


def test_exhausted_scan_satisfies_any_depth():
    from dashboard.api.services.chat import cache
    cache.put("pi", 80, _rows(5, "pi"), "")  # saw the whole store
    hit = cache.get("pi", 1000)
    assert hit is not None and len(hit[0]) == 5


def test_shallow_refresh_keeps_deeper_cached_rows():
    from dashboard.api.services.chat import cache
    cache.put("claude", 80, _rows(80), "")
    fresh = _rows(80)[-15:]  # newest 15, retitled by the refresh
    for r in fresh:
        r["title"] = "fresh"
    cache.put("claude", 15, fresh, "")
    hit = cache.get("claude", 80)
    assert hit is not None and len(hit[0]) == 80
    assert hit[0][0]["title"] == "fresh"


def test_refresh_deeper_request_mid_scan_is_not_dropped():
    from dashboard.api.services.chat import cache
    started = threading.Event()
    release = threading.Event()
    calls = []

    def scan(agent, limit):
        calls.append(limit)
        if limit == 15:
            started.set()
            release.wait(5)
        return _rows(limit), ""

    t = threading.Thread(target=cache.refresh, args=("claude", 15, scan))
    t.start()
    assert started.wait(5)
    cache.refresh("claude", 40, scan)  # deeper, mid-scan: queued
    release.set()
    t.join(5)
    assert calls == [15, 40]
    assert cache.get("claude", 40) is not None


def test_failed_scan_keeps_good_rows_and_surfaces_error_stale():
    from dashboard.api.services.chat import cache
    cache.put("claude", 80, _rows(3), "")
    cache.put("claude", 80, [], "claude: boom")
    hit = cache.get("claude", 15)
    assert hit is not None and len(hit[0]) == 3 and hit[1] == "claude: boom"


# ------------------------------------------------------------- endpoint
@pytest.fixture()
def client(_db_env):
    return signed_in_client(PW, step_up=True)


def _seed_index(n=40):
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    store.replace_discovered("claude", _rows(n), limit=1000)


def test_sessions_serves_index_without_sync_scan(client, monkeypatch):
    from dashboard.api.services.chat import discovery
    _seed_index(40)
    release = threading.Event()

    def slow_discover(agent, limit=None):
        release.wait(10)  # a scan that would blow the switch budget
        return _rows(40)

    monkeypatch.setattr(discovery, "discover", slow_discover)
    result = {}

    def call():
        result["r"] = client.get("/api/chat/sessions?agent=claude&limit=15&offset=0")

    t = threading.Thread(target=call)
    t0 = time.monotonic()
    t.start()
    t.join(3)
    elapsed = time.monotonic() - t0
    release.set()
    assert not t.is_alive(), "sessions list blocked on the discovery scan"
    assert elapsed < 3
    body = result["r"].json()
    assert len(body["sessions"]) == 15
    assert body["total"] == 40 and body["has_more"] is True
    assert body["stale"] is True  # refresh running behind
    # Let the background refresh land before the next test swaps the
    # DB path under it.
    from dashboard.api.services.chat import cache as disc_cache
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        hit = disc_cache.get("claude", 15)
        if hit is not None and not hit[2]:
            break
        time.sleep(0.02)


def test_sessions_lazy_pagination_pages(client, monkeypatch):
    from dashboard.api.services.chat import discovery
    _seed_index(40)
    # Background refresh re-scans the same store (bounded by limit).
    monkeypatch.setattr(
        discovery, "discover",
        lambda a, limit=None: _rows(40)[::-1][:limit or 40])
    p1 = client.get("/api/chat/sessions?agent=claude&limit=15&offset=0").json()
    p2 = client.get("/api/chat/sessions?agent=claude&limit=15&offset=15").json()
    p3 = client.get("/api/chat/sessions?agent=claude&limit=15&offset=30").json()
    ids = [s["id"] for s in p1["sessions"] + p2["sessions"] + p3["sessions"]]
    assert len(ids) == 40 and len(set(ids)) == 40  # no overlap, no gaps
    assert p1["has_more"] and p2["has_more"] and not p3["has_more"]
    assert p1["sessions"][0]["id"] == "s39"  # newest first


# --------------------------------------------------------- meta cache
def test_claude_meta_cache_skips_unchanged_files(tmp_path, monkeypatch):
    from dashboard.api.services.chat import discovery
    from dashboard.api.services.chat.discovery_pkg import claude as claude_pkg
    from dashboard.api.services.chat.discovery_pkg import rust_cli

    proj = tmp_path / ".claude" / "projects" / "-x"
    proj.mkdir(parents=True)
    f = proj / "s1.jsonl"
    f.write_text(json.dumps({
        "type": "user", "cwd": "/x", "timestamp": "2026-12-31T00:00:00Z",
        "message": {"role": "user", "content": "hello title"},
    }) + "\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(rust_cli, "meta_batch", lambda a, items: None)
    calls = []
    real_meta = claude_pkg._claude_meta

    def counting(path, slug):
        calls.append(str(path))
        return real_meta(path, slug)

    monkeypatch.setattr(claude_pkg, "_claude_meta", counting)
    assert discovery.discover("claude")[0]["title"] == "hello title"
    assert len(calls) == 1
    assert discovery.discover("claude")[0]["title"] == "hello title"
    assert len(calls) == 1, "unchanged transcript was re-parsed"
    with f.open("a") as fh:  # file changed: meta must be re-read
        fh.write(json.dumps({
            "type": "assistant", "timestamp": "2026-12-31T01:00:00Z",
            "message": {"role": "assistant", "content": "hi"},
        }) + "\n")
    discovery.discover("claude")
    assert len(calls) == 2


def test_hermes_read_history_matches_by_head_id(tmp_path, monkeypatch):
    from dashboard.api.services.chat import discovery
    from dashboard.api.services.chat.discovery_pkg import hermes as hermes_pkg

    sdir = tmp_path / ".hermes" / "sessions"
    sdir.mkdir(parents=True)

    def dump(name, sid, text):
        (sdir / name).write_text(json.dumps({
            "timestamp": "2026-12-31T00:00:00", "session_id": sid,
            "request": {"body": {"messages": [
                {"role": "user", "content": text},
                {"role": "assistant", "content": "reply " + text},
            ]}},
        }))

    for i in range(20):
        dump(f"dump{i}.json", f"other-{i}", f"noise {i}")
    dump("target.json", "wanted-1", "the real question")
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = []
    real_meta = hermes_pkg._hermes_meta

    def counting(path, data=None):
        calls.append(path.name)
        return real_meta(path, data)

    monkeypatch.setattr(hermes_pkg, "_hermes_meta", counting)
    msgs = discovery.read_history("hermes", "wanted-1")
    assert [m["content"] for m in msgs] == [
        "the real question", "reply the real question"]
    assert calls == ["target.json"], (
        f"full meta parsed for non-target dumps: {calls}")


# ------------------------------------------------------------ misc hot
def test_permission_mode_valid_row_needs_no_settings_read(monkeypatch):
    from dashboard.api.services.chat import store

    def boom():
        raise AssertionError("settings read for a valid row")

    monkeypatch.setattr(store, "get_settings", boom)
    assert store.session_permission_mode({"permission_mode": "full"}) == "full"
    assert store.session_permission_mode(
        {"permission_mode": "workspace"}) == "ask"  # legacy map
    assert store.session_permission_mode(
        {"permission_mode": ""}, default="full") == "full"


def test_agents_payload_cached(monkeypatch):
    from dashboard.api.routers.chat_pkg import discovery as disc

    disc._agents_cache_clear()
    probes = []
    monkeypatch.setattr(disc, "require_session", lambda req: None)
    monkeypatch.setattr(disc, "rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(
        disc.proxy_client, "reachable",
        lambda timeout=1.0: probes.append(1) or True)
    monkeypatch.setattr(disc.runtime_service, "status",
                        lambda: {"running": True})
    first = disc.agents(None)
    second = disc.agents(None)
    assert first == second
    assert len(probes) == 1, "proxy re-probed inside the cache TTL"
    disc._agents_cache_clear()
