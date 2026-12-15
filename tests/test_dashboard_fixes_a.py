"""Partition A regression tests: backend non-chat dashboard fixes.

Covers session revoke by digest prefix, log-parser capture groups,
audit-anchor ordering, key import, log tail bounds, and the low-severity
batch (host parsing, lockout reset, ports_state, backups, redaction...).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

PW = "pw-Long-Enough-1"


@pytest.fixture()
def client(_db_env):
    from _chat_helpers import signed_in_client
    return signed_in_client(PW, step_up=True)


# ---------------------------------------------------------------------------
# 1. Session revoke by digest prefix
# ---------------------------------------------------------------------------
def test_revoke_session_by_prefix(client):
    from dashboard.api import security

    other = security.create_session("testclient", "other-device")
    prefix = security.session_digest_prefix(other)
    listed = {s["id"] for s in security.list_sessions()}
    assert prefix in listed  # the id the UI sees is what revoke accepts

    # current in the overview is the caller's digest prefix, matching list ids
    body = client.get("/api/security").json()
    mine = security.session_digest_prefix(client.cookies.get("atlas_session"))
    assert body["current"] == mine
    assert mine in {s["id"] for s in body["sessions"]}

    r = client.post("/api/security/sessions/revoke",
                    json={"session_id": prefix})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert security.get_valid_session(other) is None

    # Already-revoked / unknown prefix -> 404, not a false ok
    r2 = client.post("/api/security/sessions/revoke",
                     json={"session_id": prefix})
    assert r2.status_code == 404
    r3 = client.post("/api/security/sessions/revoke",
                     json={"session_id": "deadbeef"})
    assert r3.status_code == 404
    # Too-short prefix never matches
    assert security.revoke_session_by_prefix(prefix[:4]) == 0
    # Current session cannot be revoked by its prefix either
    r4 = client.post("/api/security/sessions/revoke",
                     json={"session_id": mine})
    assert r4.status_code == 400


def test_revoke_ambiguous_prefix_revokes_nothing(_db_env):
    from dashboard.api import db, security

    ts = db.now()
    with db.connect() as conn:
        for suffix in ("a" * 56, "b" * 56):
            conn.execute(
                "INSERT INTO sessions (id, created_at, last_seen, expires_at,"
                " ip, user_agent, revoked) VALUES (?,?,?,?,?,?,0)",
                ("abcd1234" + suffix, ts, ts, ts + 3600, "1.2.3.4", "x"))
    assert security.revoke_session_by_prefix("abcd1234") == -1
    with db.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE revoked = 0").fetchone()["n"]
    assert n == 2


# ---------------------------------------------------------------------------
# 2 + 14. Log parser groups + Bearer redaction
# ---------------------------------------------------------------------------
def test_log_parser_done_and_warn_groups():
    from dashboard.api.services.log_service import parse_line

    done = parse_line(
        "11:57:07  SUCCESS ✓ fb34f0 200 OPENAI/baidu/ernie-5.5:free")
    assert done["kind"] == "done" and done["id"] == "fb34f0"
    assert done["ok"] is True and done["status"] == 200
    assert done["tail"] == "OPENAI/baidu/ernie-5.5:free"

    failed = parse_line("11:38:31  ERROR   ✗ REQ 36edb7")
    assert failed["kind"] == "done" and failed["id"] == "36edb7"
    assert failed["ok"] is False and failed["status"] is None

    warn = parse_line(
        "11:37:55  WARNING req=2b9ecc key_idx=23 upstream rejected "
        "status=429 stream=1")
    assert warn["kind"] == "warn" and warn["id"] == "2b9ecc"
    assert warn["key_index"] == 23 and warn["status"] == 429
    assert "upstream rejected" in warn["detail"]


def test_redact_bearer_forms():
    from dashboard.api.services.log_service import redact

    tok = "abcdefgh12345678"
    assert tok not in redact(f"Authorization: Bearer {tok} end")
    assert tok not in redact(f"Bearer {tok}")
    assert tok not in redact(f'"api_key": "{tok}"')
    assert tok not in redact(f"api_key={tok}")


# ---------------------------------------------------------------------------
# 3. Audit anchor ordering
# ---------------------------------------------------------------------------
def test_audit_anchor_never_goes_backwards(_db_env, tmp_path, monkeypatch):
    from dashboard.api import security

    monkeypatch.setattr(security, "AUDIT_ANCHOR_PATH", tmp_path / "anchor.json")
    monkeypatch.setattr(security, "AUDIT_HMAC_KEY", b"k" * 32)

    # Stale save is ignored
    security._save_anchor(5, "h5")
    security._save_anchor(3, "h3")
    anchor = json.loads((tmp_path / "anchor.json").read_text())
    assert anchor["last_id"] == 5 and anchor["last_hmac"] == "h5"

    # Concurrent audits: anchor ends at the true head, chain verifies
    (tmp_path / "anchor.json").unlink()
    threads = [threading.Thread(target=security.audit,
                                 args=(f"ev{i}", "", "", ""))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ok, broken_at, state = security.verify_audit_chain()
    assert ok, (broken_at, state)
    anchor = json.loads((tmp_path / "anchor.json").read_text())
    from dashboard.api import db
    with db.connect() as conn:
        head = conn.execute(
            "SELECT MAX(id) AS id FROM audit_log").fetchone()["id"]
    assert anchor["last_id"] == head


# ---------------------------------------------------------------------------
# 4. Key import: trailing newline + disabled duplicate
# ---------------------------------------------------------------------------
@pytest.fixture()
def key_file(tmp_path, monkeypatch):
    import proxy.config as cfg
    p = tmp_path / "keys.txt"
    monkeypatch.setattr(cfg, "KEY_FILE", str(p))
    monkeypatch.setattr(cfg, "FALLBACK_KEY_FILE", str(p))
    return p


def test_import_keys_no_trailing_newline(key_file):
    from dashboard.api.services import key_service as ks

    key_file.write_text("sk-or-v1-" + "a" * 24)  # no trailing newline
    res = ks.import_keys(["sk-or-v1-" + "b" * 24])
    assert res["added"] == 1
    lines = key_file.read_text().splitlines()
    assert lines == ["sk-or-v1-" + "a" * 24, "sk-or-v1-" + "b" * 24]


def test_import_disabled_key_is_duplicate_not_reenabled(key_file):
    from dashboard.api.services import key_service as ks

    disabled = "sk-or-v1-" + "c" * 24
    key_file.write_text(f"#{disabled}\n")
    res = ks.import_keys([disabled])
    assert res["added"] == 0 and res["duplicates"] == 1
    assert key_file.read_text() == f"#{disabled}\n"  # still disabled, no copy


# ---------------------------------------------------------------------------
# 5. Log tail: backfill tail-seek, partial lines, bounded poll
# ---------------------------------------------------------------------------
def test_log_tail_backfill_and_partial_line(tmp_path):
    from dashboard.api.services.log_service import LogTail

    p = tmp_path / "proxy.log"
    lines = [f"11:57:0{i % 10}  INFO    ▶ abc{i:03d} OPENAI model-{i} STREAM"
             for i in range(50)]
    p.write_text("\n".join(lines) + "\n")
    tail = LogTail(p)
    assert tail.backfill(max_lines=10) == 10
    assert len(tail.requests(limit=100)) == 10

    # Partial line is held, then ingested whole once completed
    with p.open("a") as fh:
        fh.write("11:58:00  SUCCESS ✓ abc049 200 OPENAI/model-49")
    assert tail.poll() == 0
    with p.open("a") as fh:
        fh.write("\n")
    assert tail.poll() == 1
    rec = [r for r in tail.requests(limit=100) if r["id"] == "abc049"]
    assert rec and rec[0]["state"] == "done" and rec[0]["status"] == 200


def test_log_tail_poll_bounded(tmp_path, monkeypatch):
    from dashboard.api.services.log_service import LogTail

    p = tmp_path / "proxy.log"
    p.write_text("".join(
        f"11:57:05  INFO    line {i}\n" for i in range(30)))
    tail = LogTail(p)
    tail.backfill(max_lines=0)
    monkeypatch.setattr(LogTail, "MAX_POLL_LINES", 10)
    # backfill(0) hands over at EOF; append 30 more and drain in batches
    with p.open("a") as fh:
        fh.write("".join(f"11:57:06  INFO    more {i}\n" for i in range(30)))
    assert tail.poll() == 10
    assert tail.poll() == 10
    assert tail.poll() == 10
    assert tail.poll() == 0


# ---------------------------------------------------------------------------
# 6. Harness install: subprocess, stdout of other threads untouched
# ---------------------------------------------------------------------------
def test_harness_apply_uses_subprocess(monkeypatch):
    from dashboard.api.services import harness_service as hs

    monkeypatch.setattr(hs, "list_harnesses", lambda: ["claude"])

    class FakeAdapter:
        def detect(self):
            return True, "found"
    monkeypatch.setattr(hs, "_adapter", lambda name: FakeAdapter())

    seen = {}

    class FakeProc:
        returncode = 0
        stdout = "installed ok\n"

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return FakeProc()
    monkeypatch.setattr(hs.subprocess, "run", fake_run)
    res = hs.apply("claude")
    assert res["ok"] is True and res["log"] == "installed ok"
    assert seen["cmd"][1] == "-c" and "dispatch" in seen["cmd"][2]
    assert seen["kw"]["stdin"] is hs.subprocess.DEVNULL


# ---------------------------------------------------------------------------
# 7. Analytics averaging + pool_index join
# ---------------------------------------------------------------------------
def test_analytics_healthy_keys_averaged(_db_env):
    from dashboard.api import db
    from dashboard.api.services import analytics_service as an

    ts = db.now()
    bucket_ts = (ts // 300) * 300
    with db.connect() as conn:
        for healthy in (10, 20, 30):
            conn.execute(
                "INSERT INTO metric_samples (ts, active_reqs, total_keys,"
                " healthy_keys, avg_latency_ms, error_rate, throughput)"
                " VALUES (?,?,?,?,?,?,?)",
                (bucket_ts + 1, 1, 40, healthy, 100.0, 0.0, 0.0))
    rows = an.series(hours=1, bucket=300)
    assert rows and rows[-1]["healthy_keys"] == 20.0  # avg, not 60


def test_key_utilisation_joins_on_pool_index(monkeypatch):
    from dashboard.api.services import analytics_service as an

    # Raw index 5 (after comments/disabled lines) is pool_index 0.
    monkeypatch.setattr(an.key_service, "list_keys", lambda: [
        {"index": 5, "pool_index": 0, "masked": "sk-or-…wxyz"},
        {"index": 6, "pool_index": None, "masked": "sk-or-…disab"},
    ])
    monkeypatch.setattr(an.proxy_client, "key_health", lambda: {"keys": [
        {"index": 0, "state": "HEALTHY", "total_errors": 1,
         "last_latency_ms": 5}]})
    monkeypatch.setattr(an.log_service.TAIL, "requests",
                        lambda limit=2000: [{"key_index": 0}] * 3)
    out = an.key_utilisation()
    assert out[0]["masked"] == "sk-or-…wxyz" and out[0]["requests"] == 3


# ---------------------------------------------------------------------------
# 8. Update check performs a real fetch
# ---------------------------------------------------------------------------
def test_check_updates_real_fetch(monkeypatch):
    from dashboard.api.services import system_service as ss

    cmds = []

    def fake_run(cmd, timeout=20.0):
        cmds.append(cmd)
        if "fetch" in cmd:
            return 0, ""
        return 0, "2"
    monkeypatch.setattr(ss, "_run", fake_run)
    monkeypatch.setattr(ss, "_UPDATES_CACHE", {"at": 0.0, "value": None})
    res = ss.check_updates()
    assert res["ok"] is True and res["behind"] == 2 and res["available"]
    fetch = [c for c in cmds if "fetch" in c][0]
    assert "--dry-run" not in fetch


# ---------------------------------------------------------------------------
# 9. .env validation + atomic writes + list runtime JSON
# ---------------------------------------------------------------------------
def test_validate_env_rejects_non_finite():
    from dashboard.api.services import config_service as cs

    for bad in ("nan", "inf", "-inf", "1e999"):
        assert cs.validate_env({"COOLDOWN_BASE_SECONDS": bad}), bad
    assert cs.validate_env({"COOLDOWN_BASE_SECONDS": "45.5"}) == []


def test_runtime_provider_list_json_and_atomic(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs

    rp = tmp_path / "runtime_provider.json"
    rp.write_text(json.dumps(["not", "a", "dict"]))
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER", rp)
    assert cs.read_runtime_provider()["provider"] == "openrouter"
    out = cs.write_runtime_provider("nvidia", "m-x")  # must not crash
    assert out["provider"] == "nvidia"
    assert json.loads(rp.read_text())["model"] == "m-x"
    assert oct(rp.stat().st_mode)[-3:] == "600"
    assert not list(tmp_path.glob(".*.tmp"))


def test_write_env_atomic_0600(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs

    env_file = tmp_path / ".env"
    env_file.write_text("LISTEN_PORT=9000\nCUSTOM=keep\n")
    os.chmod(env_file, 0o644)
    monkeypatch.setattr(cs, "ENV_FILE", env_file)
    res = cs.write_env({"LISTEN_PORT": "9100"}, backup=False)
    assert res["ok"] is True
    assert "LISTEN_PORT=9100" in env_file.read_text()
    assert "CUSTOM=keep" in env_file.read_text()
    assert oct(env_file.stat().st_mode)[-3:] == "600"
    assert not list(tmp_path.glob(".*.tmp"))


# ---------------------------------------------------------------------------
# 10 + 14. Import-file size cap; rejected import is not ok:true
# ---------------------------------------------------------------------------
def test_import_key_file_size_cap(client, tmp_path, monkeypatch):
    from dashboard.api.routers import keys as keys_router

    big = tmp_path / "big.txt"
    big.write_text("sk-or-v1-" + "a" * 100 + "\n")
    monkeypatch.setattr(keys_router, "MAX_IMPORT_FILE_BYTES", 10)
    import dashboard.api.config as dash_config
    monkeypatch.setattr(dash_config, "REPO_ROOT", tmp_path)
    r = client.post("/api/keys/import-file",
                    json={"path": str(big), "password": PW})
    assert r.status_code == 413


# ---------------------------------------------------------------------------
# 11. Password change cannot re-set the current password
# ---------------------------------------------------------------------------
def test_password_change_same_as_current_rejected(client):
    r = client.post("/api/security/password",
                    json={"current": PW, "new": PW})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# 12. Non-dict proxy JSON does not 500
# ---------------------------------------------------------------------------
def test_proxy_client_non_dict_json(monkeypatch):
    from dashboard.api.services import proxy_client as pc

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return ["not", "a", "dict"]

    class FakeClient:
        def get(self, url, timeout=None):
            return FakeResp()
    monkeypatch.setattr(pc, "_shared_client", lambda: FakeClient())
    data, err = pc._get("/health")
    assert data is None and err == "bad_json"
    summary = pc.live_summary()
    assert summary["reachable"] is False
    assert summary["keys"]["total"] == 0


def test_overview_non_dict_detail(client, monkeypatch):
    import dashboard.api.services.proxy_client as pc
    monkeypatch.setattr(pc, "live_summary",
                        lambda: {"keys": {"in_flight": 0}})
    monkeypatch.setattr(pc, "key_health",
                        lambda: {"keys": ["junk", 42, None]})
    r = client.get("/api/overview")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# 13 + 14. Host parsing, auth_status IP pinning, lockout reset
# ---------------------------------------------------------------------------
def test_host_only_parsing():
    from dashboard.api.main import _host_only

    assert _host_only("[::1]:8080") == "::1"
    assert _host_only("[::1]") == "::1"
    assert _host_only("LOCALHOST:8080") == "localhost"
    assert _host_only("Example.COM.") == "example.com"
    assert _host_only("") == ""


def test_auth_status_ip_pinning(client, _db_env):
    from dashboard.api import security

    # Session minted for a different IP: status must say unauthenticated
    foreign = security.create_session("203.0.113.9", "elsewhere")
    client.cookies.set("atlas_session", foreign)
    r = client.get("/api/auth/status")
    assert r.json()["authenticated"] is False


def test_lockout_resets_on_success(_db_env):
    from dashboard.api import security

    ip = "198.51.100.7"
    for _ in range(5):
        security.record_login(ip, "", False)
    assert security.lockout_remaining(ip) > 0
    security.record_login(ip, "", True)
    assert security.lockout_remaining(ip) == 0
    # New failures after the success count from zero again
    for _ in range(4):
        security.record_login(ip, "", False)
    assert security.lockout_remaining(ip) == 0


# ---------------------------------------------------------------------------
# 14. ports_state, backups, unit_status, models audit
# ---------------------------------------------------------------------------
def test_ports_state_corrupt_quarantined(tmp_path, monkeypatch):
    from dashboard.api import ports_state as ps

    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
    state = tmp_path / "ports_state.json"
    state.write_text("{corrupt json with harness records")
    out = ps.sync_ports_state(proxy=9999)
    data = json.loads(out.read_text())
    assert data["proxy"]["active_port"] == 9999
    quarantined = list(tmp_path.glob("ports_state.json.corrupt-*"))
    assert len(quarantined) == 1
    assert "harness records" in quarantined[0].read_text()
    assert not list(tmp_path.glob(".*.tmp"))


def test_backup_unique_and_no_symlink_follow(tmp_path, monkeypatch):
    from dashboard.api.services import system_service as ss

    monkeypatch.setattr(ss, "BACKUP_DIR", tmp_path / "backups")
    envf = tmp_path / ".env"
    envf.write_text("X=1\n")
    monkeypatch.setattr(ss, "ENV_FILE", envf)
    monkeypatch.setattr(ss, "ATLAS_ROOT", tmp_path)
    secret = tmp_path / "outside.txt"
    secret.write_text("outside-content")
    proxy_data = tmp_path / "data" / "proxy_data"
    proxy_data.mkdir(parents=True)
    (proxy_data / "real.txt").write_text("real")
    (proxy_data / "link.txt").symlink_to(secret)

    r1 = ss.backup_config("same")
    r2 = ss.backup_config("same")  # same second: must not merge
    assert r1["ok"] and r2["ok"] and r1["backup"] != r2["backup"]
    link = Path(r1["backup"]) / "proxy_data" / "link.txt"
    assert link.is_symlink()  # preserved as link, target not copied in
    assert (Path(r1["backup"]) / "proxy_data" / "real.txt").exists()

    backups = ss.list_backups()
    assert len(backups) == 2


def test_list_backups_stat_race_and_symlink(tmp_path, monkeypatch):
    from dashboard.api.services import system_service as ss

    bdir = tmp_path / "backups"
    bdir.mkdir()
    (bdir / "real").mkdir()
    (bdir / "link").symlink_to(tmp_path)
    monkeypatch.setattr(ss, "BACKUP_DIR", bdir)
    out = ss.list_backups()
    assert [b["name"] for b in out] == ["real"]


def test_unit_status_bad_mainpid(monkeypatch):
    from dashboard.api.services import system_service as ss

    monkeypatch.setattr(ss, "_run", lambda cmd, timeout=20.0: (
        0, "ActiveState=active\nSubState=running\nMainPID=not-a-pid"))
    st = ss.unit_status("atlas-proxy.service")
    assert st["pid"] == 0 and st["active"] == "active"


def test_models_switch_failure_no_success_audit(client, monkeypatch):
    from dashboard.api import security
    from dashboard.api.services import model_service as ms

    monkeypatch.setattr(ms, "switch", lambda p, m: {
        "ok": False, "restart": "boom"})
    r = client.post("/api/models/switch", json={
        "provider": "openrouter", "model": "m1", "password": PW})
    assert r.status_code == 502
    events = [a["event"] for a in security.recent_audit(20)]
    assert "model_switched" not in events
    assert "model_switch_failed" in events


def test_topics_ticker_pushes_off_loop_and_cancels(monkeypatch):
    import asyncio

    from dashboard.api import main as dash_main
    from dashboard.api.routers import monitor

    push_threads = []
    monkeypatch.setattr(monitor, "_push_live",
                        lambda: push_threads.append(threading.get_ident()))
    monkeypatch.setattr(monitor, "_push_logs", lambda: None)

    async def run():
        task = asyncio.create_task(dash_main._topics_ticker())
        await asyncio.sleep(2.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.done()
    asyncio.run(run())
    assert push_threads and push_threads[0] != threading.get_ident()
