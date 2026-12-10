"""Regression tests for the 10/10 fix sweep (verified findings from the
codebase rating). Each test pins one previously-broken behaviour:

1. owner_key stability across password change / Argon2 rehash (was:
   HMAC(password_hash) orphaned every chat row on any credential change)
2. audit prune keeps the chain verifiable (was: never called, and
   would have broken verification if it had been)
3. update_session column allowlist (was: unvalidated interpolation)
4. explicit-journal rollback restores files (was: ports_cli rollback
   silently no-opped on an unregistered journal)
5. updater verify never vacuous-passes; github rollback restores HEAD
6. pid identity guard (was: pidfile PIDs signalled blindly)
7. proxy: non-dict trim tolerance, non-ASCII auth token, empty-pool 503,
   _by_id orphan pruning, streaming GeneratorExit cleanup
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))




# ---------------------------------------------------------------------------
# 1. owner_key stability
# ---------------------------------------------------------------------------
def test_owner_key_stable_across_password_change_and_rehash(_db_env):
    from dashboard.api import db, security
    db.init_db()
    ok, msg = security.create_admin("admin", "old-password-1")
    assert ok, msg
    k1 = security.owner_key()
    assert k1
    # Legacy backfill path: a pre-column admin row (owner_key='') gets
    # the legacy HMAC value minted once and persisted.
    k_again = security.owner_key()
    assert k_again == k1

    # Password change (routers/security.py flow).
    admin = security.get_admin()
    security.record_password_history(admin["password_hash"])
    new_hash = security.hash_password("new-password-2")
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin SET password_hash=?, password_changed_at=? WHERE id=1",
            (new_hash, db.now()))
    assert security.owner_key() == k1

    # Silent rehash (auth.py / deps.py upgrade path).
    ok2, nh = security.verify_password("new-password-2", new_hash)
    assert ok2
    if nh:
        with db.connect() as conn:
            conn.execute("UPDATE admin SET password_hash=? WHERE id=1", (nh,))
    assert security.owner_key() == k1

    # Chat rows stamped with the key remain owned after the changes.
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    s = store.create_session("claude", title="t", owner=k1)
    assert store.owned_by(s["id"], k1)


def test_owner_key_legacy_backfill_matches_old_derivation(_db_env):
    """Pre-column installs: owner_key() backfills the legacy
    HMAC(password_hash) value so existing row stamps stay valid."""
    import hashlib
    import hmac as _hmac

    from dashboard.api import db, security
    db.init_db()
    ok, _ = security.create_admin("admin", "pw-one-123")
    assert ok
    # Simulate a legacy row: clear the minted key, stamp rows with the
    # old derivation.
    with db.connect() as conn:
        conn.execute("UPDATE admin SET owner_key='' WHERE id=1")
    admin = security.get_admin()
    secret = hashlib.sha256(admin["password_hash"].encode()).digest()
    legacy = _hmac.new(secret, f"chat-owner:{admin['username']}".encode(),
                       hashlib.sha256).hexdigest()
    assert security.owner_key() == legacy
    # Persisted: survives a subsequent password change (the whole point).
    with db.connect() as conn:
        conn.execute("UPDATE admin SET password_hash=? WHERE id=1",
                     (security.hash_password("pw-two-456"),))
    assert security.owner_key() == legacy


def test_restamp_owner_moves_rows(_db_env):
    from dashboard.api import db, security
    db.init_db()
    ok, _ = security.create_admin("admin", "pw-one-123")
    assert ok
    from dashboard.api.services.chat import store
    from dashboard.api.services.chat import terminal as term_svc
    store.init_chat_tables()
    s = store.create_session("claude", title="t", owner="OLDKEY")
    assert store.restamp_owner("OLDKEY", "NEWKEY") == 1
    assert store.owned_by(s["id"], "NEWKEY")
    assert store.restamp_owner("", "NEWKEY") == 0
    assert store.restamp_owner("NEWKEY", "NEWKEY") == 0
    assert term_svc.restamp_owner("", "X") == 0


# ---------------------------------------------------------------------------
# 2. audit prune
# ---------------------------------------------------------------------------
def test_audit_prune_keeps_chain_verifiable(_db_env, monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUDIT_HMAC_KEY", "k" * 64)
    # AUDIT_HMAC_KEY is read at import; reload the config-bound name.
    import dashboard.api.security as sec
    monkeypatch.setattr(sec, "AUDIT_HMAC_KEY", b"k" * 64)
    from dashboard.api import db
    db.init_db()
    # Fresh anchor in the temp data dir so prior test state cannot leak.
    sec.AUDIT_ANCHOR_PATH.unlink(missing_ok=True)
    for i in range(6):
        sec.audit(f"ev{i}")
    ok, _, state = sec.verify_audit_chain()
    assert ok and state == "ok"
    removed = sec.prune_audit_log(keep=2)
    assert removed == 4
    ok2, _, state2 = sec.verify_audit_chain()
    assert ok2 and state2 == "ok", state2
    # Pruning under the bound is a no-op and stays verifiable.
    assert sec.prune_audit_log(keep=100) == 0
    ok3, _, _ = sec.verify_audit_chain()
    assert ok3


# ---------------------------------------------------------------------------
# 3. update_session allowlist
# ---------------------------------------------------------------------------
def test_update_session_allowlist(_db_env):
    from dashboard.api import db, security
    db.init_db()
    security.create_admin("admin", "pw-one-123")
    from dashboard.api.services.chat import store
    store.init_chat_tables()
    s = store.create_session("claude", title="t", owner="k")
    with pytest.raises(ValueError, match="owner"):
        store.update_session(s["id"], owner="evil")
    with pytest.raises(ValueError):
        store.update_session(s["id"], **{"title=?; DROP TABLE chat_session; --": "x"})
    store.update_session(s["id"], title="renamed")
    assert store.get_session(s["id"])["title"] == "renamed"


# ---------------------------------------------------------------------------
# 4. explicit-journal rollback
# ---------------------------------------------------------------------------
def test_explicit_journal_rollback_restores(tmp_path):
    from harness.core import FileChange, _rollback, _RollbackJournal, _set_ctx_journal
    f = tmp_path / "cfg.txt"
    f.write_text("NEW")
    ch = FileChange(path=f, original_content="ORIG", new_content="NEW", mode=None)
    j = _RollbackJournal()
    j.record(ch)
    _set_ctx_journal(None)  # ctx empty — the old ports_cli bug shape
    _rollback("test", journal=j)
    assert f.read_text() == "ORIG"


def test_ctx_journal_rollback_still_works(tmp_path):
    from harness.core import FileChange, _rollback, _RollbackJournal, _set_ctx_journal
    f = tmp_path / "cfg2.txt"
    f.write_text("NEW")
    ch = FileChange(path=f, original_content="ORIG", new_content="NEW", mode=None)
    j = _RollbackJournal()
    j.record(ch)
    _set_ctx_journal(j, "codex")
    try:
        _rollback("ctx test")
        assert f.read_text() == "ORIG"
    finally:
        _set_ctx_journal(None)


def test_empty_journal_rollback_is_honest_noop(tmp_path, capsys):
    from harness.core import _rollback, _RollbackJournal, _set_ctx_journal
    _set_ctx_journal(None)
    _rollback("nothing", journal=_RollbackJournal())  # must not raise/claim
    out = capsys.readouterr().out
    assert "nothing to restore" in out


# ---------------------------------------------------------------------------
# 5. updater verify + rollback
# ---------------------------------------------------------------------------
def test_updater_verify_never_vacuous(tmp_path):
    from updater import verify
    # A tree with no proxy/main at all must FAIL, not pass vacuously.
    ok, msg = verify(tmp_path)
    assert ok is False and "import check failed" in msg


def test_updater_verify_passes_on_real_tree():
    from updater import verify
    ok, msg = verify(REPO)
    assert ok is True, msg


def test_rollback_github_restores_head(tmp_path, monkeypatch):
    import updater
    calls = []

    class R:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = ""
            self.stderr = "boom" if rc else ""

    def fake_git(*args, cwd=None, timeout=60.0):
        calls.append(args)
        return R(0 if "reset" in args else 1)

    monkeypatch.setattr(updater, "_git", fake_git)
    ok, msg = updater._rollback_github(tmp_path, "abc123def456")
    assert ok is True
    assert calls and calls[0][0] == "reset" and "abc123def456" in calls[0]

    def fake_git_fail(*args, cwd=None, timeout=60.0):
        return R(1)

    monkeypatch.setattr(updater, "_git", fake_git_fail)
    ok2, msg2 = updater._rollback_github(tmp_path, "abc123")
    assert ok2 is False and "boom" in msg2


# ---------------------------------------------------------------------------
# 6. pid identity guard
# ---------------------------------------------------------------------------
def test_pid_identity_self_python():
    from runtime_pkg.base import (
        _argv_matches_markers,
        _pid_identity_state,
        pid_identity_ok,
        pid_is_ours,
    )
    # Anchored matching: a bare interpreter with no -m token is NOT ours
    # for any marker (substring matching would have passed it).
    assert _pid_identity_state(os.getpid(), ("python",)) is False
    assert pid_identity_ok(os.getpid(), markers=("python",)) is False
    # The anchored matcher itself: python exe + discrete -m token passes;
    # marker embedded in a longer path/arg does not.
    assert _argv_matches_markers(["python", "-m", "proxy.main"], ("proxy.main",)) is True
    assert _argv_matches_markers(["python.exe", "myproxy.main"], ("proxy.main",)) is False
    assert _argv_matches_markers(["python", "--label=proxy.main"], ("proxy.main",)) is False
    assert _argv_matches_markers(["/bin/cat", "-m", "proxy.main"], ("proxy.main",)) is False
    # pid_is_ours() with default markers looks for Atlas processes —
    # the pytest process is (correctly) not one.
    assert pid_is_ours(os.getpid()) is False
    assert pid_is_ours(os.getpid(), allow_unverifiable=True) is False


def test_pid_identity_dead_pid():
    from runtime_pkg.base import pid_identity_ok, pid_is_ours
    assert pid_identity_ok(99999999) is False
    assert pid_is_ours(99999999) is False
    assert pid_is_ours(0) is False
    assert pid_is_ours(-1) is False


def test_windows_identity_requires_marker_in_commandline(monkeypatch):
    """Review finding: any python.exe must NOT pass on Windows.

    The CIM command-line query must contain the requested marker;
    a foreign python's command line returns False, and an
    unverifiable query (CIM failure/empty) returns None (fail-closed
    for signal decisions) — never True on image name alone.
    """
    from types import SimpleNamespace

    import runtime_pkg.base as base

    def fake_run_factory(cmdline):
        def fake(cmd, timeout=2.0):
            return SimpleNamespace(
                returncode=0, stdout=cmdline + "\n", stderr="")
        return fake

    # Simulate the Windows branch: os.name is checked in the function,
    # so drive it via the CIM path by patching os.name view is messy;
    # instead assert the contract directly through _run_quiet stubbing
    # when the platform branch is taken. On POSIX we can't enter the
    # nt branch without patching os.name — do exactly that.
    orig_name = base.os.name
    try:
        monkeypatch.setattr(base.os, "name", "nt")
        # Trusted PowerShell resolution must not depend on PATH in tests.
        monkeypatch.setattr(base, "_powershell_path", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
        monkeypatch.setattr(
            base, "_run_quiet",
            fake_run_factory("python.exe C:\\other\\app.py"))
        assert base._pid_identity_state(4242, ("proxy.main",)) is False
        monkeypatch.setattr(
            base, "_run_quiet",
            fake_run_factory("python.exe -m proxy.main"))
        assert base._pid_identity_state(4242, ("proxy.main",)) is True
        # CIM empty (no access / no such process) -> None, not True.
        monkeypatch.setattr(base, "_run_quiet", fake_run_factory(""))
        assert base._pid_identity_state(4242, ("proxy.main",)) is None
        assert base.pid_identity_ok(4242, markers=("proxy.main",)) is False
    finally:
        monkeypatch.setattr(base.os, "name", orig_name)


def test_dashboard_stop_fails_closed_on_verifier_error(tmp_path, monkeypatch):
    """Review finding: an exception in the identity verifier must
    refuse the kill (return 1), never fall through to os.kill."""
    import dashboard_cli as dc
    import runtime_pkg.base as base
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    pidf = tmp_path / "dashboard.pid"
    pidf.write_text("4242")
    monkeypatch.setattr(dc, "_dashboard_pidfile", lambda: pidf)
    monkeypatch.setattr(dc, "_dashboard_pid", lambda: 4242)
    killed = []
    monkeypatch.setattr(dc.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    def boom(pid, markers):
        raise RuntimeError("verifier exploded")

    monkeypatch.setattr(base, "_pid_identity_state", boom)
    assert dc.cmd_stop(None) == 1
    assert killed == []  # never signalled on verifier failure
    # Explicit operator override still works (the documented escape hatch).
    monkeypatch.setenv("ATLAS_ALLOW_UNVERIFIABLE_PID_KILL", "1")
    # Even with the override, a *raising* verifier refuses (fail closed
    # on errors; the override covers "unverifiable", not "exploded").
    assert dc.cmd_stop(None) == 1
    assert killed == []


def test_nohup_stop_refuses_foreign_pid(tmp_path, monkeypatch):
    """A stale pidfile naming a live-but-foreign PID must not be killed."""
    import runtime_pkg.nohup as nh
    from runtime_pkg.base import RuntimeEnv
    from runtime_pkg.nohup import NohupRuntime
    env = RuntimeEnv(os="linux", is_root=True, sudo_works=True,
                     has_systemctl=True, systemd_pid1=True,
                     has_user_systemd=False, has_loginctl=True,
                     tmux_bin=None, has_nohup=True)
    pidf = tmp_path / "run.pid"
    pidf.write_text("4242")
    killed = []
    monkeypatch.setattr(nh.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(nh, "pid_is_ours", lambda pid, allow_unverifiable=False: False)
    rt = NohupRuntime(env, tmp_path, tmp_path / "py", pidf, tmp_path / "run.log")
    ok, msg = rt.stop()
    assert ok is True
    assert killed == []  # never signalled
    assert not pidf.exists()  # stale pidfile cleared
    assert "not a live Atlas" in msg


def test_systemd_quote():
    from runtime_pkg.systemd import _systemd_quote
    assert _systemd_quote("/usr/bin/python") == "/usr/bin/python"
    assert _systemd_quote("/home/jane doe/py") == '"/home/jane doe/py"'
    assert _systemd_quote('/opt/a"b') == '"/opt/a\\"b"'


def test_launchd_plist_escapes_xml(tmp_path):
    from runtime_pkg.base import RuntimeEnv
    from runtime_pkg.launchd import LaunchdRuntime
    env = RuntimeEnv(os="macos", is_root=False, sudo_works=False,
                     has_systemctl=False, systemd_pid1=False,
                     has_user_systemd=False, has_loginctl=False,
                     tmux_bin=None, has_nohup=False, has_launchctl=True)
    rt = LaunchdRuntime(env, tmp_path / "Tom & Jerry <dir>",
                        "svc", tmp_path / "Tom & Jerry" / "py",
                        tmp_path / "log<a>.log")
    plist = rt._plist()
    assert "<dir>" not in plist  # raw markup gone
    assert "&amp;" in plist and "&lt;" in plist


def test_windows_data_dir_honours_override(tmp_path, monkeypatch):
    from runtime_pkg.base import RuntimeEnv
    from runtime_pkg.windows import WindowsRuntime
    env = RuntimeEnv(os="windows", is_root=False, sudo_works=False,
                     has_systemctl=False, systemd_pid1=False,
                     has_user_systemd=False, has_loginctl=False,
                     tmux_bin=None, has_nohup=False, has_tasklist=True)
    data = tmp_path / "npm-data"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data))
    rt = WindowsRuntime(env, tmp_path, "svc", tmp_path / "py.exe",
                        tmp_path / "run.log")
    assert rt._data_dir() == data
    monkeypatch.delenv("ATLAS_DATA_DIR")
    assert rt._data_dir() == tmp_path / "data"


def test_dashboard_setup_paths_honour_data_dir(tmp_path, monkeypatch):
    from setup import dashboard_setup as ds
    assert ds.dashboard_pid_file(tmp_path) == tmp_path / "data" / "dashboard.pid"
    data = tmp_path / "npmdata"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data))
    assert ds.dashboard_pid_file(tmp_path) == data / "dashboard.pid"
    assert ds.dashboard_log_file(tmp_path) == data / "dashboard.log"


# ---------------------------------------------------------------------------
# 7. proxy minimal fixes
# ---------------------------------------------------------------------------
def test_trim_tolerates_non_dict():
    from proxy.translation_pkg.trim import _message_tokens, _trim_messages
    assert _message_tokens("not-a-dict") >= 1
    assert _message_tokens(None) >= 1
    out = _trim_messages(
        [{"role": "user", "content": "hi"}, "junk", 7], 1000)
    assert len(out) == 3


def test_auth_gate_non_ascii_token_is_401_not_crash():
    from proxy.auth_gate import AuthGateMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def drive(headers):
        sent = []

        async def send(m):
            sent.append(m)

        async def recv():
            return {}

        mw = AuthGateMiddleware(app, token="s3cret-token")
        scope = {"type": "http", "client": ("203.0.113.9", 5000),
                 "headers": headers, "method": "GET", "path": "/v1/models"}
        await mw(scope, recv, send)
        return sent[0]["status"]

    tok = "Bearer tökén".encode("latin-1")
    assert asyncio.run(drive([(b"authorization", tok)])) == 401
    assert asyncio.run(drive([(b"authorization", b"Bearer s3cret-token")])) == 200
    assert asyncio.run(drive([(b"authorization", b"Bearer wrong")])) == 401


def test_forward_empty_pool_is_503_not_bare_500():
    """Behavioural: drive ProxyCore.forward() with an empty pool.

    The previous version asserted on source text (inspect.getsource) —
    deleting the 503 handler kept it green. This drives the real
    coroutine with a dummy client (next_key raises before any I/O).
    """
    import httpx as _httpx

    from proxy.keypool import KeyPool
    from proxy.proxy import ProxyCore

    async def main():
        core = ProxyCore(KeyPool([]))
        core.client = _httpx.AsyncClient()  # never used: pool raises first
        try:
            resp = await core.forward(
                "POST", "https://upstream.invalid/v1/chat/completions",
                body=b'{"model":"m","messages":[]}',
                request_id="rid-empty-pool",
            )
        finally:
            await core.client.aclose()
        assert resp.status_code == 503
        body = resp.body.decode()
        assert "No upstream API keys are configured" in body

    asyncio.run(main())


def test_keypool_reload_prunes_by_id():
    from proxy.keypool import KeyPool
    pool = KeyPool(["k1", "k2", "k3"])
    ids_before = set(pool._by_id)
    assert len(ids_before) == 3

    async def main():
        await pool.reload_keys(["k2", "k4"])
        # k1/k3 orphans pruned; k4 new. Exactly the live set remains.
        assert len(pool._by_id) == 2
        assert {i.key for i in pool._by_id.values()} == {"k2", "k4"}
        # acquire/release on a pruned index are tolerated no-ops.
        await pool.acquire(999999)
        await pool.release(999999)
        await pool.mark_success(999999, 1.0)
        await pool.mark_error(999999, 500)

    asyncio.run(main())


def test_streaming_cleanup_releases_after_aclose():
    """GeneratorExit path: aclose mid-stream must free sem + in-flight."""
    from proxy.streaming import _StreamForwardMixin

    class FakeUpstream:
        headers = {"content-type": "text/event-stream"}
        status_code = 200

        def __init__(self):
            self.closed = False

        async def aiter_raw(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            await asyncio.sleep(3600)
            yield b'data: [DONE]\n\n'

        async def aclose(self):
            self.closed = True

    class FakePool:
        def __init__(self):
            self.in_flight = 1

        async def mark_success(self, idx, ms):
            pass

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

        async def fake_probe(upstream, idx, rid, free_sem_acquired=False):
            return upstream.aiter_raw()

        host._open_upstream_stream = fake_open
        host._probe_empty_openai_stream = fake_probe
        resp = await host._stream_forward(
            "POST", "https://x/v1/chat/completions", {}, b"{}", 0,
            "rid-test", time.perf_counter())
        it = resp.body_iterator
        await it.__anext__()
        await it.aclose()  # must not raise
        assert up.closed is True
        assert host.pool.in_flight == 0
        assert host._free_sem._value == 5

    asyncio.run(main())


def test_try_begin_double_admit_race():
    """Two concurrent try_begin calls on a cold session: exactly one wins."""
    from dashboard.api.services.chat import runtime as rt

    async def main():
        sid = "race-sid-1"
        rt._sessions.pop(sid, None)
        rt._admit.pop(sid, None)
        r1, r2 = await asyncio.gather(
            rt.try_begin(sid), rt.try_begin(sid))
        assert sorted([r1, r2]) == [False, True]
        assert rt.is_busy(sid) is True
        rt.release(sid)
        assert rt.is_busy(sid) is False
        rt._sessions.pop(sid, None)
        rt._admit.pop(sid, None)

    asyncio.run(main())


def test_session_create_is_atomic_under_write_lock(_db_env):
    """create_session holds write_lock (concurrency cap is atomic). The
    observable contract: N rapid creates keep active <= cap."""
    from dashboard.api import db, security
    db.init_db()
    security.create_admin("admin", "pw-one-123")
    cap = security.MAX_CONCURRENT_SESSIONS
    for _ in range(cap + 3):
        security.create_session("127.0.0.1", "ua")
    with db.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE revoked=0").fetchone()["n"]
    assert n <= cap
