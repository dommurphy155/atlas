"""Coverage: chat cache + platform PTY + security audit/lockout internals.

PTY tests spawn a real /bin/sh under tmp (loopback-only, no network);
windows platform is exercised with a fake pywinpty-shaped proc.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))


@pytest.fixture()
def _db_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    return tmp_path


# ---------------------------------------------------------------------------
# chat cache
# ---------------------------------------------------------------------------
def test_cache_get_refresh_put_invalidate():
    from dashboard.api.services.chat import cache as c
    c.invalidate()
    assert c.get("claude", 20) is None
    rows = [{"id": str(i)} for i in range(5)]
    c.put("claude", 20, rows, "")
    got = c.get("claude", 20)
    assert got is not None and got[0] == rows and got[2] is False  # fresh
    # Limit slicing: a limit=2 view truncates, keyed by (agent, limit).
    assert c.get("claude", 2) is None  # different key -> miss
    # Stale after TTL.
    ts, r, e = c._cache[("claude", 20)]
    c._cache[("claude", 20)] = (ts - c.TTL_SECONDS - 1, r, e)
    assert c.get("claude", 20)[2] is True
    # Refresh stores scan output; scan failure records the error string.
    c.refresh("codex", 10, lambda a, lim: ([{"id": "x"}], ""))
    assert c.get("codex", 10)[0] == [{"id": "x"}]

    def boom(a, lim):
        raise RuntimeError("scan exploded")

    c.refresh("hermes", 10, boom)
    got_err = c.get("hermes", 10)
    assert got_err[0] == [] and "exploded" in got_err[1]
    # Invalidate one agent, then all.
    c.invalidate("claude")
    assert c.get("claude", 20) is None
    c.invalidate()
    assert c.get("codex", 10) is None


# ---------------------------------------------------------------------------
# platform PTY (real /bin/sh on POSIX; fake proc shapes for windows)
# ---------------------------------------------------------------------------
def test_posix_platform_shell_candidates_and_pty_roundtrip(tmp_path, monkeypatch):
    from dashboard.api.services.chat.platform import PosixPlatform, get_platform
    p = PosixPlatform()
    assert isinstance(get_platform(), PosixPlatform)
    cands = p.shell_candidates()
    assert cands and all(Path(c).is_absolute() for c in cands)
    assert p.default_shell() in cands
    shell = p.default_shell()
    h = p.spawn_pty(shell, str(tmp_path), 80, 24)
    try:
        assert h.pid > 0 and h.master_fd is not None
        p.write(h, b"echo atlas-pty-ok\n")
        buf = b""
        deadline = time.time() + 5
        while time.time() < deadline and b"atlas-pty-ok" not in buf:
            chunk = p.read(h, 4096)
            if chunk:
                buf += chunk
        assert b"atlas-pty-ok" in buf
        p.resize(h, 100, 30)  # must not raise
        assert p.poll(h) is None  # still running
    finally:
        p.kill(h)
    assert p.read(h) == b""  # closed handle: master_fd dropped
    p.kill(h)  # idempotent


def test_windows_platform_fake_proc(tmp_path, monkeypatch):
    from dashboard.api.services.chat.platform import WindowsPlatform

    class FakeProc:
        pid = 777

        def __init__(self):
            self.written = ""
            self.alive = True
            self.exitstatus = None

        def read(self, n):
            return "hello"

        def write(self, s):
            self.written += s

        def setwinsize(self, rows, cols):
            self.size = (rows, cols)

        def terminate(self, force=True):
            self.alive = False

        def isalive(self):
            return self.alive

    fake_mod = type(sys)("winpty")
    spawned = {}

    class FakePtyProcess:
        @staticmethod
        def spawn(shell, dimensions=None, cwd=None):
            spawned["shell"] = shell
            return FakeProc()

    fake_mod.PtyProcess = FakePtyProcess
    monkeypatch.setitem(sys.modules, "winpty", fake_mod)
    w = WindowsPlatform()
    assert w.shell_candidates() == ["pwsh", "powershell", "cmd"]
    h = w.spawn_pty("pwsh", str(tmp_path), 80, 24)
    assert h.kind == "winpty" and h.pid == 777
    assert w.read(h) == b"hello"
    w.write(h, b"dir\n")
    assert h.proc.written == "dir\n"
    w.resize(h, 90, 25)
    assert h.proc.size == (25, 90)
    assert w.poll(h) is None  # alive
    h.proc.alive = False
    h.proc.exitstatus = 3
    assert w.poll(h) == 3
    w.kill(h)
    w.kill(h)  # idempotent


def test_windows_platform_missing_pywinpty(monkeypatch):
    from dashboard.api.services.chat.platform import WindowsPlatform
    monkeypatch.setitem(sys.modules, "winpty", None)
    w = WindowsPlatform()
    with pytest.raises(RuntimeError, match="pywinpty"):
        w.spawn_pty("pwsh", "/tmp", 80, 24)


# ---------------------------------------------------------------------------
# security: audit chain / lockout / sessions internals
# ---------------------------------------------------------------------------
def test_audit_chain_write_verify_prune_rebaseline(_db_env, monkeypatch):
    from dashboard.api import security
    monkeypatch.setattr(security, "AUDIT_ANCHOR_PATH", _db_env / "anchor.json")
    monkeypatch.setattr(security, "AUDIT_HMAC_KEY", b"unit-test-audit-key-32-bytes!!")
    security.create_admin("admin", "pw-Long-Enough-1")
    security.audit("e1", "admin", "127.0.0.1", "d1")
    security.audit("e2", "admin", "127.0.0.1", "d2")
    security.flush_pending_audit()
    ok, _broken, state = security.verify_audit_chain()
    assert ok is True, state
    # Anchor roundtrip.
    security.anchor_audit_chain()
    assert (_db_env / "anchor.json").exists()
    anchor = security._load_anchor()
    assert anchor.get("last_id") is not None
    # Rebaseline on a healthy chain rewrites the anchor without raising.
    security.rebaseline_audit_anchor()
    assert security._load_anchor().get("last_id") is not None
    # Pruning oldest rows breaks genesis verification BY DESIGN: the retained
    # head's HMAC binds a deleted predecessor. Pin that contract — prune
    # without rebaseline must read as broken, never silently ok.
    removed = security.prune_audit_log(keep=1)
    assert removed >= 1
    ok2, _broken2, _state2 = security.verify_audit_chain()
    assert ok2 is False
    # Corrupt anchor is reported invalid, never silently trusted.
    (_db_env / "anchor.json").write_text("{bad")
    assert security._load_anchor().get("_invalid") is True


def test_security_lockout_and_recovery_throttle(_db_env):
    from dashboard.api import security
    security.create_admin("admin", "pw-Long-Enough-1")
    ip = "203.0.113.7"
    assert security.login_locked(ip) is False
    for _ in range(20):
        security.record_login(ip, "admin", False)
    assert security.login_locked(ip) is True
    assert security.lockout_remaining(ip) > 0
    assert security._lockout_duration(0) == 0
    assert security._lockout_duration(5) > 0
    # A success does not erase recent failures (window is count-based by
    # design) — a fresh IP is of course unlocked.
    security.record_login(ip, "admin", True)
    assert security.login_locked("198.51.100.23") is False
    # Recovery codes: generate + redeem once; reuse fails.
    codes = security.generate_recovery_codes(2)
    assert len(codes) == 2
    assert security.check_recovery_code(codes[0], ip) is True
    assert security.check_recovery_code(codes[0], ip) is False


def test_security_sessions_and_csrf(_db_env):
    from dashboard.api import security
    security.create_admin("admin", "pw-Long-Enough-1")
    sid = security.create_session("127.0.0.1", "pytest")
    sess = security.get_valid_session(sid)
    assert sess is not None
    assert security.session_ip_matches(sess, "127.0.0.1") is True
    assert security.session_ip_matches(sess, "198.51.100.9") is False
    csrf = sess["csrf_token"]
    assert security.csrf_valid(sid, csrf) is True
    assert security.csrf_valid(sid, "forged-value") is False
    assert security.csrf_valid("bogus-sid", csrf) is False
    listed = security.list_sessions()
    assert len(listed) >= 1
    assert security.revoke_session(sid) is True
    assert security.get_valid_session(sid) is None
    assert security.get_valid_session(None) is None
    assert security.get_valid_session("") is None


def test_security_totp_roundtrip_and_replay(_db_env, monkeypatch):
    from dashboard.api import security
    monkeypatch.setattr(security, "TOTP_ENCRYPTION_KEY", b"unit-test-key-material-32bytes!!")
    secret = security.new_totp_secret()
    assert secret
    uri = security.totp_provisioning_uri(secret, "admin")
    assert uri.startswith("otpauth://")
    assert security.totp_encryption_configured() is True
    enc = security._totp_encrypt(secret)
    assert enc != secret
    assert security._totp_decrypt(enc) == secret
    # Legacy plaintext read path (migration): non-enc values pass through.
    assert security._totp_decrypt("legacy-plaintext") == "legacy-plaintext"
    assert security._totp_decrypt("enc:garbage!!") is None
    assert security.verify_totp(secret, "000000") is False
    assert security.verify_totp(None, "123456") is False
    assert security.verify_totp(secret, None) is False
