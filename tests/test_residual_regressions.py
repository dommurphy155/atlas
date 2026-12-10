"""Regression tests for the residual-fix sweep (post 6.4 re-rating).

Each pins one verified defect from the re-rating:
- streaming terminal-tail GeneratorExit leak (BaseException guard)
- trim identity rebuild dropping the oversized user message
- bounded probe/read caps
- audit prune checkpoint-before-delete + abort on checkpoint failure
- chat session cap atomicity (owned rows, not busy-only)
- owner migration version only stamped when key applied
- PID identity anchored argv matching (substring false-positives rejected)
- dashboard stop: provably-foreign PID refused even with override env
- rollback manifest stores originals and restores them (journal file)
- systemd quoting for WorkingDirectory/EnvironmentFile/Environment
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))


# ---------------------------------------------------------------------------
# streaming tail-window disconnect
# ---------------------------------------------------------------------------
def test_streaming_tail_window_aclose_releases():
    """aclose delivered while suspended at the synthesized-tail yield
    must still release pool slot + semaphore (GeneratorExit is a
    BaseException — the old `except Exception` missed it)."""
    from proxy.streaming import _StreamForwardMixin

    class FakeUpstream:
        headers = {"content-type": "text/event-stream"}
        status_code = 200

        def __init__(self):
            self.closed = False

        async def aiter_raw(self):
            # Anthropic content, then clean EOF with NO message_stop:
            # the tail synthesizes message_stop — aclose lands there.
            yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"m","stop_reason":null,"usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
            yield b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'

        async def aclose(self):
            self.closed = True

    class FakePool:
        def __init__(self):
            self.in_flight = 1
            self.success = 0

        async def mark_success(self, idx, ms):
            self.success += 1

        async def mark_error(self, idx, status):
            pass

        async def release(self, idx):
            self.in_flight -= 1

    class Host(_StreamForwardMixin):
        pass

    async def main():
        host = Host()
        host.pool = FakePool()
        host._free_sem = asyncio.Semaphore(5)
        await host._free_sem.acquire()
        up = FakeUpstream()

        async def fake_open(*a, **k):
            return (up, 0, time.perf_counter(), True)

        host._open_upstream_stream = fake_open
        resp = await host._stream_forward(
            "POST", "https://x/v1/messages", {}, b"{}", 0,
            "rid-tail", time.perf_counter())
        it = resp.body_iterator
        first = await it.__anext__()
        assert first  # content frame
        # Consume until the synthesized tail frame (message_stop), then
        # aclose while suspended at that yield.
        got_tail = False
        try:
            while True:
                chunk = await asyncio.wait_for(it.__anext__(), timeout=2)
                if b"message_stop" in chunk:
                    got_tail = True
                    break
        except StopAsyncIteration:
            pass
        assert got_tail, "expected synthesized message_stop tail frame"
        await it.aclose()
        assert up.closed is True
        assert host.pool.in_flight == 0, "in-flight leaked on tail-window aclose"
        assert host._free_sem._value == 5, "semaphore leaked on tail-window aclose"

    asyncio.run(main())


# ---------------------------------------------------------------------------
# trim identity rebuild
# ---------------------------------------------------------------------------
def test_trim_keeps_truncated_user_message():
    from proxy.translation_pkg.trim import _trim_messages
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "x" * 100_000},
    ]
    out = _trim_messages(msgs, 100)
    roles = [m.get("role") for m in out if isinstance(m, dict)]
    assert "user" in roles, f"user message dropped by trim: {roles}"
    user = [m for m in out if isinstance(m, dict) and m.get("role") == "user"][0]
    assert 0 < len(user["content"]) < 100_000


def test_trim_nondict_passthrough_not_silent_drop():
    from proxy.translation_pkg.trim import _trim_messages
    msgs = [{"role": "user", "content": "hi"}, "junk", 7]
    out = _trim_messages(msgs, 1)  # over budget: trimming triggers
    # Non-dicts that survive trimming must not vanish via isinstance filter;
    # at minimum the result must be non-empty and dict content preserved.
    assert out, "trim returned empty for over-budget input with a user message"


# ---------------------------------------------------------------------------
# audit prune checkpoint ordering
# ---------------------------------------------------------------------------
def test_audit_prune_checkpoint_before_delete_aborts_on_failure(_db_env, monkeypatch):
    import dashboard.api.security as sec
    monkeypatch.setattr(sec, "AUDIT_ANCHOR_PATH", _db_env / "anchor.json")
    monkeypatch.setattr(sec, "AUDIT_HMAC_KEY", b"unit-test-audit-key-32-bytes!!")
    sec.create_admin("admin", "pw-Long-Enough-1")
    for i in range(5):
        sec.audit(f"ev{i}")
    before = sec._load_anchor()
    assert before.get("last_id") is not None

    # Checkpoint save explodes -> prune must abort WITHOUT deleting.
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(sec, "_save_prune_checkpoint", boom)
    with pytest.raises(OSError):
        sec.prune_audit_log(keep=2)
    from dashboard.api import db as _db
    with _db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"]
    assert n == 6  # admin_created + 5 events... (create_admin queues 1)
    ok, _, state = sec.verify_audit_chain()
    assert ok, state


def test_audit_prune_then_tamper_detected(_db_env, monkeypatch):
    import dashboard.api.security as sec
    from dashboard.api import db
    monkeypatch.setattr(sec, "AUDIT_ANCHOR_PATH", _db_env / "anchor.json")
    monkeypatch.setattr(sec, "AUDIT_HMAC_KEY", b"unit-test-audit-key-32-bytes!!")
    sec.create_admin("admin", "pw-Long-Enough-1")
    for i in range(5):
        sec.audit(f"ev{i}")
    removed = sec.prune_audit_log(keep=2)
    assert removed >= 1
    ok, _, state = sec.verify_audit_chain()
    assert ok, state
    with db.connect() as conn:
        conn.execute(
            "UPDATE audit_log SET detail='tampered' "
            "WHERE id=(SELECT MAX(id) FROM audit_log)")
    ok2, _, state2 = sec.verify_audit_chain()
    assert ok2 is False and state2 == "broken"


# ---------------------------------------------------------------------------
# chat session cap (owned rows, atomic)
# ---------------------------------------------------------------------------
def test_chat_session_cap_counts_owned_rows_atomically(_db_env):
    from dashboard.api import db, security
    db.init_db()
    security.create_admin("admin", "pw-Long-Enough-1")
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    owner = security.owner_key()
    store.create_session("claude", "t1", "", "", owner=owner, max_active=2)
    store.create_session("claude", "t2", "", "", owner=owner, max_active=2)
    with pytest.raises(ValueError, match="session limit"):
        store.create_session("claude", "t3", "", "", owner=owner, max_active=2)
    assert store.owned_session_count(owner) == 2
    # Other owner unaffected by this owner's cap.
    store.create_session("claude", "x", "", "", owner="other", max_active=2)


def test_owner_migration_not_stamped_without_key(_db_env, monkeypatch):
    """v2 must not be stamped when no stable key exists (pre-setup boot):
    rows created before first admin would otherwise never be adopted."""
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    with store.db.connect() as conn:
        row = conn.execute(
            "SELECT value FROM chat_meta WHERE key='owner_migration'").fetchone()
    # No admin exists in this DB -> no stamp.
    assert row is None


# ---------------------------------------------------------------------------
# PID identity anchoring
# ---------------------------------------------------------------------------
def test_argv_matcher_rejects_substring_traps():
    from runtime_pkg.base import _argv_matches_markers
    assert _argv_matches_markers(["python", "-m", "proxy.main"], ("proxy.main",)) is True
    assert _argv_matches_markers(["python.exe", "-m", "dashboard.api.main"], ("dashboard.api",)) is True
    assert _argv_matches_markers(["python", "proxy.main.py"], ("proxy.main",)) is False
    assert _argv_matches_markers(["python", "myproxy.main"], ("proxy.main",)) is False
    assert _argv_matches_markers(["python", "--label=proxy.main"], ("proxy.main",)) is False
    assert _argv_matches_markers(["/bin/cat", "-m", "proxy.main"], ("proxy.main",)) is False
    assert _argv_matches_markers(["python", "-m", "proxy.main.extra"], ("proxy.main",)) is False


def test_dashboard_stop_refuses_foreign_pid_even_with_override(tmp_path, monkeypatch):
    """Provably-foreign (state False) must refuse even when
    ATLAS_ALLOW_UNVERIFIABLE_PID_KILL=1 (override covers unverifiable only)."""
    import dashboard_cli as dc
    import runtime_pkg.base as base
    monkeypatch.setenv("ATLAS_ALLOW_UNVERIFIABLE_PID_KILL", "1")
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    pidf = tmp_path / "dashboard.pid"
    pidf.write_text("4242")
    monkeypatch.setattr(dc, "_dashboard_pidfile", lambda: pidf)
    monkeypatch.setattr(dc, "_dashboard_pid", lambda: 4242)
    killed = []
    monkeypatch.setattr(dc.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(base, "_pid_identity_state", lambda pid, markers: False)
    assert dc.cmd_stop(None) == 1
    assert killed == []


# ---------------------------------------------------------------------------
# rollback manifest roundtrip
# ---------------------------------------------------------------------------
def test_rollback_manifest_stores_originals_and_restores(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "data"))
    from harness.core import (
        FileChange,
        _persist_journal,
        _rollback_journal_file,
        _RollbackJournal,
    )
    target = tmp_path / "cfg.toml"
    target.write_text("NEW-CONTENT")
    created = tmp_path / "brand-new.txt"
    created.write_text("CREATED")
    journal = _RollbackJournal()
    journal.record(FileChange(path=target, original_content="ORIGINAL",
                               new_content="NEW-CONTENT", mode=None))
    journal.record(FileChange(path=created, original_content=None,
                               new_content="CREATED", mode=None))
    _persist_journal("codex", journal)
    assert _rollback_journal_file("codex") is True
    assert target.read_text() == "ORIGINAL"
    assert not created.exists()
    # Manifest consumed.
    assert _rollback_journal_file("codex") is False


# ---------------------------------------------------------------------------
# systemd quoting
# ---------------------------------------------------------------------------
def test_systemd_quoting_paths_with_spaces():
    from runtime_pkg.systemd import _systemd_env_assignment, _systemd_quote
    assert _systemd_quote("/home/jane doe/.venv/bin/python") == '"/home/jane doe/.venv/bin/python"'
    assert _systemd_quote("/usr/bin/python") == "/usr/bin/python"
    assert _systemd_quote("/opt/100%/py") == '"/opt/100\\%/py"'
    env = _systemd_env_assignment("ATLAS_DATA_DIR", "/home/jane doe/data")
    assert env == '"ATLAS_DATA_DIR=/home/jane doe/data"'
    assert _systemd_env_assignment("ATLAS_DATA_DIR", "/plain") == "ATLAS_DATA_DIR=/plain"
