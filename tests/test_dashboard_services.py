"""Coverage for dashboard services: key_service + config_service.

These own credential-file mutations — the highest-stakes dashboard code
after auth. Tests use a tmp key file via proxy.config monkeypatching
(KEY_FILE is frozen at import, so patch the module attribute the
service reads through _proxy_config()).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


@pytest.fixture()
def key_file(tmp_path, monkeypatch):
    import proxy.config as cfg
    p = tmp_path / "keys.txt"
    p.write_text("sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa\n# a comment\n\nsk-or-v1-bbbbbbbbbbbbbbbbbbbbbbbb\n")
    monkeypatch.setattr(cfg, "PROVIDER", "openrouter")
    monkeypatch.setattr(cfg, "KEY_FILE", str(p))
    monkeypatch.setattr(cfg, "FALLBACK_KEY_FILE", str(p))
    return p


def test_mask_and_fingerprint(key_file):
    from dashboard.api.services import key_service as ks
    assert ks.mask("sk-or-v1-abcdefghij") == "sk-or-…ghij"
    assert ks.mask("short") == "••••"
    fp = ks.fingerprint("sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa")
    assert len(fp) == 12 and fp != "sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa"


def test_list_keys_masks_and_joins_pool_index(key_file, monkeypatch):
    from dashboard.api.services import key_service as ks
    monkeypatch.setattr(ks, "_live_by_index", lambda: {
        0: {"state": "HEALTHY", "in_flight": 2, "total_requests": 5},
        1: {"state": "COOLING", "in_flight": 0},
    })
    rows = ks.list_keys()
    assert len(rows) == 2
    assert rows[0]["pool_index"] == 0 and rows[0]["state"] == "HEALTHY"
    assert rows[0]["total_requests"] == 5
    assert rows[1]["pool_index"] == 1 and rows[1]["state"] == "COOLING"
    assert "aaaaaaaaaaaaaaaa" not in rows[0]["masked"]


def test_list_keys_disabled_and_duplicate_lines(tmp_path, monkeypatch):
    import proxy.config as cfg
    from dashboard.api.services import key_service as ks
    p = tmp_path / "keys.txt"
    p.write_text("sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa\n"
                 "#sk-or-v1-bbbbbbbbbbbbbbbbbbbbbbbb\n"
                 "sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa\n")
    monkeypatch.setattr(cfg, "PROVIDER", "openrouter")
    monkeypatch.setattr(cfg, "KEY_FILE", str(p))
    monkeypatch.setattr(cfg, "FALLBACK_KEY_FILE", str(p))
    monkeypatch.setattr(ks, "_live_by_index", lambda: {})
    rows = ks.list_keys()
    enabled = [r for r in rows if r["enabled"]]
    disabled = [r for r in rows if not r["enabled"]]
    assert len(enabled) == 2  # duplicate line listed, no pool slot
    assert enabled[1]["pool_index"] is None
    assert len(disabled) == 1 and disabled[0]["state"] == "DISABLED"


def test_import_keys_dedupes_and_rejects(key_file):
    from dashboard.api.services import key_service as ks
    res = ks.import_keys(["sk-or-v1-cccccccccccccccccccccccc", "sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa", "bogus", "sk-or-v1-dddddddddddddddddddddddd, sk-or-v1-eeeeeeeeeeeeeeeeeeeeeeee"])
    assert res["added"] == 3, res
    assert res["duplicates"] == 1
    assert res["rejected"] == 1
    assert "sk-or-v1-cccccccccccccccccccccccc" in key_file.read_text()


def test_set_enabled_toggles_comment(key_file):
    from dashboard.api.services import key_service as ks
    fp_a = ks.fingerprint("sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa")
    assert ks.set_enabled(fp_a, False) is True
    text = key_file.read_text()
    assert "#sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa" in text
    assert ks.set_enabled(fp_a, True) is True
    assert "#sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa" not in key_file.read_text()
    assert ks.set_enabled("nonexistent-fp", False) is False


def test_remove_key(key_file):
    from dashboard.api.services import key_service as ks
    fp_b = ks.fingerprint("sk-or-v1-bbbbbbbbbbbbbbbbbbbbbbbb")
    assert ks.remove_key(fp_b) is True
    assert "bbbbbbbbbbbbbbbbbbbbbbbb" not in key_file.read_text()
    assert ks.remove_key(fp_b) is False
    assert oct(key_file.stat().st_mode)[-3:] == "600"


def test_configured_counts_matches_list_keys_without_live(key_file, monkeypatch):
    # Critic batch 1: Overview must agree with API Keys when proxy down.
    from dashboard.api.services import key_service as ks
    monkeypatch.setattr(ks, "_live_by_index", lambda: {})
    with key_file.open("a") as fh:
        fh.write("#sk-or-v1-cccccccccccccccccccc\n")
    counts = ks.configured_counts()
    rows = ks.list_keys()
    assert counts == {"total": 3, "enabled": 2, "disabled": 1, "keyless": False}
    assert counts["total"] == len(rows)
    assert counts["enabled"] == sum(1 for r in rows if r["enabled"])


def test_dashboard_unit_status_never_inactive_while_serving(monkeypatch):
    from dashboard.api.services import system_service as ss
    monkeypatch.setattr(ss, "unit_status", lambda unit: {
        "unit": unit, "active": "inactive", "sub": "dead", "pid": 0,
        "since": "", "loaded": True})
    st = ss.dashboard_unit_status()
    assert st["active"] == "active"
    assert st["pid"] > 0
    assert "not under systemd" in st["sub"]


def test_pool_summary_counts(key_file, monkeypatch):
    from dashboard.api.services import key_service as ks
    monkeypatch.setattr(ks, "_live_by_index", lambda: {})
    s = ks.pool_summary()
    assert s["total"] == 2 and s["enabled"] == 2 and s["disabled"] == 0


# ---------------------------------------------------------------------------
# config_service
# ---------------------------------------------------------------------------
def test_read_env_and_validate(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    env_file = tmp_path / ".env"
    env_file.write_text("# comment\nLISTEN_PORT=9000\nCUSTOM_KEY=keepme\n")
    monkeypatch.setattr(cs, "ENV_FILE", env_file)
    out = cs.read_env()
    items = {i["key"]: i for i in out["items"]}
    assert items["LISTEN_PORT"]["value"] == "9000"
    assert items["LISTEN_PORT"]["overridden"] is True
    assert items["LISTEN_HOST"]["overridden"] is False
    # Validation: newline injection + bad types rejected.
    assert cs.validate_env({"LISTEN_PORT": "1\nEVIL=1"})
    assert cs.validate_env({"LISTEN_PORT": "not-a-number"})
    assert cs.validate_env({"LISTEN_PORT": "70000"})
    assert cs.validate_env({"LISTEN_PORT": "9001"}) == []


def test_write_env_preserves_unmanaged_and_backs_up(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    env_file = tmp_path / ".env"
    env_file.write_text("# header\nLISTEN_PORT=9000\nCUSTOM_KEY=keepme\n")
    monkeypatch.setattr(cs, "ENV_FILE", env_file)
    res = cs.write_env({"LISTEN_PORT": "9100", "LOG_LEVEL": "DEBUG"}, backup=False)
    assert res["ok"] is True
    text = env_file.read_text()
    assert "LISTEN_PORT=9100" in text
    assert "CUSTOM_KEY=keepme" in text  # unmanaged preserved verbatim
    assert "# header" in text
    # Injection attempt refused wholesale.
    bad = cs.write_env({"LISTEN_PORT": "1\nLD_PRELOAD=/tmp/evil.so"}, backup=False)
    assert bad["ok"] is False
    assert "LD_PRELOAD" not in env_file.read_text()


def test_preview_env_diff(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    env_file = tmp_path / ".env"
    env_file.write_text("LISTEN_PORT=9000\n")
    monkeypatch.setattr(cs, "ENV_FILE", env_file)
    prev = cs.preview_env({"LISTEN_PORT": "9000", "LOG_LEVEL": "INFO"})
    changes = {c["key"]: c for c in prev["changes"]}
    assert "LISTEN_PORT" not in changes
    assert changes["LOG_LEVEL"]["to"] == "INFO"
    assert prev["errors"] == []


def test_runtime_provider_roundtrip(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    rp = tmp_path / "runtime_provider.json"
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER", rp)
    assert cs.read_runtime_provider()["provider"] == "openrouter"
    out = cs.write_runtime_provider("nvidia", "model-x")
    assert out["provider"] == "nvidia" and out["model"] == "model-x"
    # Merge preserves CLI-owned fields.
    rp.write_text(json.dumps({"provider": "openrouter", "model": "", "selected_at": 5}))
    out2 = cs.write_runtime_provider("openrouter", "m2")
    assert out2["selected_at"] != 5 and out2["model"] == "m2"
    assert cs.resolved()["provider"] == "openrouter"


def test_parse_env_quotes_and_comments():
    from dashboard.api.services.config_service import parse_env
    out = parse_env('# c\nA=1\nB="two"\nC=\'three\'\nBADLINE\n=novalue\n')
    assert out == {"A": "1", "B": "two", "C": "three"}


# ---------------------------------------------------------------------------
# model_service
# ---------------------------------------------------------------------------
def test_model_service_catalogue_unknown_and_serialise(monkeypatch):
    from dashboard.api.services import model_service as ms
    unknown = ms.catalogue("no-such-provider")
    assert unknown["ok"] is False and "Unknown provider" in unknown["error"]
    assert ms._ctx(0) == "—" and ms._ctx(500) == "500"
    assert ms._ctx(2000) == "2k" and ms._ctx(2_000_000) == "2M"
    provs = ms.providers()
    assert {p["key"] for p in provs} >= {"openrouter", "nvidia"}


def test_model_service_switch_writes_and_restarts(tmp_path, monkeypatch):
    from dashboard.api.services import config_service as cs
    from dashboard.api.services import model_service as ms
    rp = tmp_path / "runtime_provider.json"
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER", rp)
    import dashboard.api.services.runtime_service as rs
    calls = []
    monkeypatch.setattr(rs, "action", lambda a: calls.append(a) or {"ok": True, "message": "ok"})
    out = ms.switch("nvidia", "some/model")
    assert out["ok"] is True and calls == ["restart"]
    assert json.loads(rp.read_text())["provider"] == "nvidia"
    bad = ms.switch("nope", "m")
    assert bad["ok"] is False


def test_model_service_catalogue_fetch_failure_is_data(monkeypatch):
    from dashboard.api.services import model_service as ms
    fake = type("M", (), {
        "PROVIDER_MENU": [type("P", (), {"key": "openrouter"})()],
        "CACHE_TTL_SECONDS": 60,
        "openrouter_models": staticmethod(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))),
        "rank": staticmethod(lambda ms_: ms_),
    })()
    monkeypatch.setattr(ms, "_models_mod", lambda: fake)
    out = ms.catalogue("openrouter")
    assert out["ok"] is False and "Fetch failed" in out["error"]


# ---------------------------------------------------------------------------
# harness_service
# ---------------------------------------------------------------------------
def test_harness_status_unknown_and_overview(monkeypatch):
    from dashboard.api.services import harness_service as hs
    monkeypatch.setattr(hs, "list_harnesses", lambda: ["claude"])
    class FakeAdapter:
        def status(self, deep=False):
            return {"name": "claude", "display": "Claude Code", "installed": True,
                    "configured": True, "active": False, "detected": "found",
                    "config_path": "/tmp/x", "detail": "routed", "error": "",
                    "verify_cmd": "", "binary": "/bin/claude", "runnable": True}
    monkeypatch.setattr(hs, "_adapter", lambda name: FakeAdapter())
    st = hs.status("claude")
    assert st["installed"] is True and st["configured"] is True
    import dashboard.api.services.proxy_client as pc
    monkeypatch.setattr(pc, "health", lambda: {"status": "ok", "listen": "127.0.0.1:8788"})
    ov = hs.overview()
    assert ov["summary"] == {"total": 1, "installed": 1, "configured": 1, "active": 0}
    assert ov["proxy"]["reachable"] is True


def test_harness_plan_not_detected_and_unknown(monkeypatch):
    from dashboard.api.services import harness_service as hs
    class FakeAdapter:
        def detect(self):
            return False, "not found"
    monkeypatch.setattr(hs, "_adapter", lambda name: FakeAdapter())
    plan = hs.plan("claude")
    assert plan["ok"] is False and plan["installed"] is False
    apply = hs.apply("no-such-harness")
    assert apply["ok"] is False and "unknown harness" in apply["error"]
    verify = hs.verify("claude")
    assert "verification error" in verify["message"] or verify["ok"] is False


def test_harness_install_state_shape():
    from dashboard.api.services import harness_service as hs
    st = hs.install_state()
    assert set(st) >= {"running", "harness", "log", "ok", "started", "finished"}


# ---------------------------------------------------------------------------
# system_service
# ---------------------------------------------------------------------------
def test_system_service_allowlist_and_run(monkeypatch):
    from dashboard.api.services import system_service as ss
    assert ss._systemctl("atlas-proxy.service", "explode")["ok"] is False
    # _run never shells untrusted strings: fixed argv only.
    rc, out = ss._run(["true"] if Path("/bin/true").exists() else ["false"])
    assert rc in (0, 1)
    rc2, out2 = ss._run(["definitely-not-a-real-binary-xyz"])
    assert rc2 == 127


def test_system_service_unit_status_and_health(monkeypatch):
    from dashboard.api.services import system_service as ss
    def fake_run(cmd, timeout=20.0):
        if "show" in cmd:
            return 0, "ActiveState=active\nSubState=running\nMainPID=123\nExecMainStartTimestamp=now"
        return 0, ""
    monkeypatch.setattr(ss, "_run", fake_run)
    st = ss.unit_status("atlas-proxy.service")
    assert st["active"] == "active" and st["pid"] == 123 and st["loaded"] is True
    # process_info for a dead pid + pid 0
    assert ss.process_info(0) == {}
    assert ss.process_info(99999999) == {}


def test_system_service_backup_and_updates_cache(tmp_path, monkeypatch):
    from dashboard.api.services import system_service as ss
    monkeypatch.setattr(ss, "BACKUP_DIR", tmp_path / "backups")
    envf = tmp_path / ".env"
    envf.write_text("SECRET=1\n")
    monkeypatch.setattr(ss, "ENV_FILE", envf)
    res = ss.backup_config("../../etc evil label!")
    assert res["ok"] is True
    dest = Path(res["backup"])
    assert dest.parent == tmp_path / "backups"
    assert ".." not in dest.name and " " not in dest.name
    # updates: cached failure is preserved verbatim (never upgraded)
    monkeypatch.setattr(ss, "_run", lambda cmd, timeout=20.0: (1, "no upstream"))
    monkeypatch.setattr(ss, "_UPDATES_CACHE", {"at": 0.0, "value": None})
    import time as _t
    ss._UPDATES_CACHE["at"] = _t.monotonic()
    ss._UPDATES_CACHE["value"] = {"available": False, "behind": 0, "ok": False, "detail": "cached"}
    assert ss.check_updates()["detail"] == "cached"


def test_system_service_change_port(tmp_path, monkeypatch):
    from dashboard.api.services import system_service as ss
    envf = tmp_path / ".env"
    envf.write_text("DASHBOARD_PORT=8080\nOTHER=keep\n")
    monkeypatch.setattr(ss, "ENV_FILE", envf)
    # system_service imports ENV_FILE from config at module level; patch there too.
    import dashboard.api.config as cfg
    monkeypatch.setattr(cfg, "ENV_FILE", envf)
    res = ss.change_port(18099)
    assert res["ok"] is True and res["port"] == 18099
    assert "DASHBOARD_PORT=18099" in envf.read_text()
    assert "OTHER=keep" in envf.read_text()
    assert ss.change_port(99999)["ok"] is False
