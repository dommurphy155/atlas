"""Coverage: atlas/bin/harness/core.py base adapter + journal/backup/state.

All filesystem work happens under tmp_path; no real harness binary is
invoked (subprocess seams mocked) and no user config is touched.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from harness import core as hc  # noqa: E402


class TinyAdapter(hc.HarnessAdapter):
    name = "tiny"
    display = "Tiny"

    def executables(self):
        return ["tiny-bin"]

    def inspect_and_plan(self):
        return hc.AdapterResult(changes=[], summary=["noop"])


# ---------------------------------------------------------------------------
# base-url resolution
# ---------------------------------------------------------------------------
def test_base_url_env_and_dotenv(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTEN_PORT", "9876")
    assert hc.get_atlas_base_url(tmp_path) == "http://127.0.0.1:9876"
    monkeypatch.delenv("LISTEN_PORT")
    (tmp_path / ".env").write_text("LISTEN_PORT=8765\n")
    assert hc.get_atlas_base_url(tmp_path) == "http://127.0.0.1:8765"
    (tmp_path / ".env").write_text("# nothing\n")
    assert hc.get_atlas_base_url(tmp_path).startswith("http://127.0.0.1:")


def test_same_base_tolerance():
    assert hc._same_base("http://localhost:8788/v1", "http://127.0.0.1:8788") is True
    assert hc._same_base("http://127.0.0.1:8788/", "http://127.0.0.1:8788") is True
    assert hc._same_base("http://127.0.0.1:9999", "http://127.0.0.1:8788") is False
    assert hc._same_base("", "http://127.0.0.1:8788") is False
    assert hc._same_base("https://example.com", "http://127.0.0.1:8788") is False


# ---------------------------------------------------------------------------
# base adapter scaffolding
# ---------------------------------------------------------------------------
def test_base_adapter_defaults():
    a = TinyAdapter()
    assert a.executables() == ["tiny-bin"]
    assert a.config_state()["points_at_proxy"] is False
    assert a._verify_static() == (False, "no static verification available")
    assert a._probe_verify() is None
    assert a.verify()[0] is False
    assert a._install_methods() == []


def test_base_detect_and_install(monkeypatch):
    a = TinyAdapter()
    monkeypatch.setattr(a, "_which", lambda: None)
    ok, msg = a.detect()
    assert ok is False and "not found" in msg
    monkeypatch.setattr(a, "_which", lambda: "/usr/bin/tiny-bin")
    monkeypatch.setattr(a, "_version_probe", lambda b, timeout=10.0: "1.2.3")
    ok, msg = a.detect()
    assert ok is True and "1.2.3" in msg
    # install: already present short-circuits.
    assert a.install()[0] is True
    # install: no methods -> helpful failure.
    monkeypatch.setattr(a, "_which", lambda: None)
    ok, msg = a.install()
    assert ok is False and "no supported installer" in msg


def test_base_install_runs_method(monkeypatch):
    a = TinyAdapter()
    monkeypatch.setattr(a, "_which", lambda: None)
    monkeypatch.setattr(a, "_install_methods", lambda: [("npm", ["npm", "i", "tiny"])])
    import subprocess as _sp

    class R:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(_sp, "run", lambda *a, **k: R())
    seq = iter([None, "/usr/local/bin/tiny-bin"])
    monkeypatch.setattr(a, "_which", lambda: next(seq, "/usr/local/bin/tiny-bin"))
    ok, msg = a.install()
    assert ok is True


def test_base_check_proxy_unreachable(monkeypatch):
    a = TinyAdapter()
    monkeypatch.setattr(hc, "get_atlas_base_url", lambda repo=None: "http://127.0.0.1:59996")
    ok, msg = a.check_proxy()
    assert ok is False


def test_detect_cache_ttl(monkeypatch):
    a = TinyAdapter()
    calls = {"n": 0}

    def fake_detect():
        calls["n"] += 1
        return True, "found"

    monkeypatch.setattr(a, "detect", fake_detect)
    hc.HarnessAdapter._detect_cache.pop("tiny", None)
    assert a._detect_cached() == (True, "found")
    assert a._detect_cached() == (True, "found")
    assert calls["n"] == 1  # second call served from cache


def test_status_fields(monkeypatch):
    a = TinyAdapter()
    monkeypatch.setattr(a, "_detect_cached", lambda ttl=30.0: (True, "found"))
    monkeypatch.setattr(a, "config_state", lambda: {"points_at_proxy": True, "endpoint": "http://127.0.0.1:8788", "exists": True, "warnings": []})
    st = a.status(deep=False)
    assert st["name"] == "tiny" and st["installed"] is True
    assert st["configured"] is True and st["active"] is False  # deep=False skips verify


# ---------------------------------------------------------------------------
# atomic write / backup / rollback journal
# ---------------------------------------------------------------------------
def test_atomic_write_and_modes(tmp_path):
    p = tmp_path / "cfg.txt"
    hc._atomic_write(p, "hello", 0o600)
    assert p.read_text() == "hello"
    assert oct(p.stat().st_mode)[-3:] == "600"
    hc._atomic_write(p, "world", None)  # preserves existing mode
    assert p.read_text() == "world"
    assert oct(p.stat().st_mode)[-3:] == "600"


def test_backup_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "_harness_repo_root", lambda: tmp_path)
    target = tmp_path / "cfg.txt"
    target.write_text("orig")
    change = hc.FileChange(path=target, original_content="orig", new_content="new")
    backups = hc._backup([change])
    assert backups and Path(backups[0]).exists()
    target.write_text("new")
    # Journal restore returns original content.
    journal = hc._RollbackJournal()
    journal.record(change)
    hc._set_ctx_journal(journal, "tiny")
    hc._rollback("test")
    assert target.read_text() == "orig"
    assert hc._ctx_journal() is None
    # New-file change rollback removes the file.
    fresh = tmp_path / "fresh.txt"
    fresh.write_text("made")
    hc._restore_file(hc.FileChange(path=fresh, original_content=None, new_content="made"))
    assert not fresh.exists()


def test_journal_persist_and_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "_harness_repo_root", lambda: tmp_path)
    journal = hc._RollbackJournal()
    journal.record(hc.FileChange(path=tmp_path / "a", original_content="1", new_content="2"))
    hc._persist_journal("tiny", journal)
    data = json.loads((tmp_path / "data" / "rollback-tiny.json").read_text())
    assert data["harness"] == "tiny" and len(data["changes"]) == 1
    hc._persist_journal("tiny", None)
    assert not (tmp_path / "data" / "rollback-tiny.json").exists()


# ---------------------------------------------------------------------------
# ports state
# ---------------------------------------------------------------------------
def test_ports_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "_ports_state_file", lambda: tmp_path / "ports_state.json")
    hc.record_harness_configured("claude", 9100)
    assert hc.get_configured_harnesses() == ["claude"]
    assert hc.get_harness_active_port("claude") == 9100
    assert hc.get_harness_active_port("codex") is None
    state = hc.get_ports_state()
    assert state["harnesses"]["claude"]["configured"] is True


def test_available_harnesses_and_load(tmp_path, monkeypatch):
    names = hc.available_harnesses()
    assert "claude" in names and "codex" in names
    adapter = hc._load_adapter("claude")
    assert adapter.name == "claude"
    with pytest.raises((KeyError, ValueError, hc.SetupError)):
        hc._load_adapter("no-such-harness")


def test_confirm_helper(monkeypatch):
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Confirm, "ask", staticmethod(lambda *a, **k: True))
    assert hc._confirm("sure?") is True
    monkeypatch.setattr(rich.prompt.Confirm, "ask", staticmethod(lambda *a, **k: False))
    assert hc._confirm("sure?") is False
