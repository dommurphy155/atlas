"""Past-session index must not vanish on transient/truncated scans.

Regression for "sometimes it's not detecting the users past sessions":
a bounded page-1 scan replaced the whole discovered index (shrinking
it), and one empty/failed scan wiped it outright.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.api.services.chat import cache, store  # noqa: E402


def _row(i: int) -> dict:
    return {"id": f"s{i}", "agent": "claude", "title": f"t{i}",
            "cwd": "/x", "project": "", "resumable": True,
            "updated_at": 1000 + i}


def _fresh_db(_db_env):
    store.init_chat_tables()


def test_truncated_scan_does_not_shrink_index(_db_env):
    _fresh_db(_db_env)
    store.replace_discovered("claude", [_row(i) for i in range(50)], limit=100)
    assert len(store.list_discovered("claude")) == 50
    # Page-1 refresh: scan bounded at 20, returns a full 20 (truncated).
    store.replace_discovered("claude", [_row(i) for i in range(30, 50)], limit=20)
    assert len(store.list_discovered("claude")) == 50


def test_complete_scan_prunes_deleted(_db_env):
    _fresh_db(_db_env)
    store.replace_discovered("claude", [_row(i) for i in range(5)], limit=100)
    # Scan saw the whole store (3 < limit): missing rows are deleted.
    store.replace_discovered("claude", [_row(i) for i in range(3)], limit=100)
    assert [r["agent_ref"] for r in store.list_discovered("claude")] == ["s2", "s1", "s0"]


def test_failed_scan_does_not_displace_cached_good_list():
    cache.invalidate()
    good = [_row(1)]
    cache.put("claude", 80, good, "")
    cache.put("claude", 80, [], "claude: boom")
    hit = cache.get("claude", 80)
    # Good rows survive; the error is surfaced (and the entry stays
    # stale so the next read retries in the background).
    assert hit is not None and hit[0] == good and "boom" in hit[1]
    cache.invalidate()


def test_failed_scan_with_no_cache_is_stale_error_not_rescan():
    cache.invalidate()
    rows, err = cache.scan_once("codex", 80, lambda a, lim: ([], "nope"))
    assert rows == [] and err == "nope"
    # Lane B: the failure is remembered as an immediately-stale error
    # entry so the next read serves the index + background-retries
    # instead of paying another synchronous scan on the switch path.
    hit = cache.get("codex", 80)
    assert hit is not None and hit[0] == [] and hit[1] == "nope"
    assert hit[2] is True  # stale: retry behind, never block
    cache.invalidate()
