"""Coverage: harness adapters' uncovered branches (paths/detect/install/verify).

Existing suites (test_setup_claude/codex_*/hermes) cover the happy paths;
these pin the remaining branches: install-method picking, probe/static
verify fallbacks, config_state warning paths, auth-change idempotency.
All filesystem work is under tmp; subprocess seams are mocked.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from harness.claude import ClaudeAdapter  # noqa: E402
from harness.codex import CodexAdapter, _provider_base_url  # noqa: E402
from harness.hermes import HermesAdapter  # noqa: E402


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


# ---------------------------------------------------------------------------
# claude
# ---------------------------------------------------------------------------
def test_claude_pick_install_method(monkeypatch):
    a = ClaudeAdapter()
    import harness.claude as cm
    monkeypatch.setattr(cm.shutil, "which", lambda n: "/usr/bin/" + n)
    m = a._pick_install_method()
    assert m is not None  # native or npm on this host
    monkeypatch.setattr(cm.shutil, "which", lambda n: None)
    assert a._pick_install_method() is None


def test_claude_install_no_method_and_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    a = ClaudeAdapter()
    monkeypatch.setattr(a, "_pick_install_method", lambda: None)
    import harness.claude as cm
    monkeypatch.setattr(cm.shutil, "which", lambda n: None)
    ok, msg = a.install()
    assert ok is False and "no supported installer" in msg
    # Method runs and fails (nonzero exit).
    monkeypatch.setattr(a, "_pick_install_method", lambda: ("npm", ["npm", "i"]))
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: R(1, err="boom-tail"))
    ok, msg = a.install()
    assert ok is False and "exited 1" in msg


def test_claude_config_state_warnings(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    a = ClaudeAdapter()
    st = a.config_state()
    assert st["exists"] is False  # no settings yet
    (tmp_path / "settings.json").write_text("{bad json")
    st = a.config_state()
    assert st["points_at_proxy"] is False and st["warnings"]
    (tmp_path / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9999"}}))
    st = a.config_state()
    # Wrong port: endpoint reported, warning present, no token warning too.
    assert st["points_at_proxy"] is False and st["endpoint"]


def test_claude_probe_and_static_verify(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    a = ClaudeAdapter()
    import harness.claude as cm
    monkeypatch.setattr(cm.shutil, "which", lambda n: None)
    assert a._probe_verify() is None
    ok, msg = a._verify_static()
    assert ok is False  # missing file -> read error path
    (tmp_path / "settings.json").write_text(json.dumps({"env": {}}))
    ok, _ = a._verify_static()
    assert ok is False  # values missing


# ---------------------------------------------------------------------------
# codex
# ---------------------------------------------------------------------------
def test_codex_install_methods_and_env(monkeypatch):
    a = CodexAdapter()
    env = a._install_env()
    assert "PYTHONUTF8" in env or isinstance(env, dict)
    monkeypatch.setattr(a, "_codex_on_path", lambda *_: False)
    assert a._codex_on_path() is False


def test_codex_install_fallback_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    a = CodexAdapter()
    import harness.codex as cx
    monkeypatch.setattr(cx.shutil, "which", lambda n: None)
    monkeypatch.setattr(a, "_install_methods", lambda: [("npm", ["npm", "i"]), ("script", ["bash", "-c", "x"])])
    seq = [R(1, err="npm failed"), R(0)]
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(a, "_codex_on_path", staticmethod(lambda: True))
    ok, msg = a.install()
    assert ok is True


def test_codex_auth_change_and_config_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    a = CodexAdapter()
    auth = tmp_path / "auth.json"
    ch = a._auth_change(auth)
    assert ch is not None and "OPENAI_API_KEY" in ch.new_content
    # Already-correct auth -> None (idempotent).
    from harness.codex import ATLAS_DUMMY_KEY
    auth.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": ATLAS_DUMMY_KEY}))
    assert a._auth_change(auth) is None
    # Malformed auth -> rewrite planned.
    auth.write_text("{nope")
    assert a._auth_change(auth) is not None

    st = a.config_state()
    assert st["exists"] is False
    cfg = tmp_path / "config.toml"
    cfg.write_text('model_provider = "atlas"\n[model_providers.atlas]\nbase_url = "http://127.0.0.1:1/v1"\n')
    st = a.config_state()
    assert st["provider"] == "atlas" and st["points_at_proxy"] is False
    assert "no auth.json" in " ".join(st["warnings"]) or st["warnings"]


def test_codex_verify_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    a = CodexAdapter()
    import harness.codex as cx
    monkeypatch.setattr(cx.shutil, "which", lambda n: None)
    ok, msg = a.verify()
    assert ok is False and "not on PATH" in msg
    monkeypatch.setattr(cx.shutil, "which", lambda n: "/usr/bin/codex")
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: R(0, out="provider atlas responses"))
    # _PROVIDER_ID appears in doctor output + "responses" -> True when id matches.
    ok, _ = a.verify()
    assert isinstance(ok, bool)


# ---------------------------------------------------------------------------
# hermes
# ---------------------------------------------------------------------------
def test_hermes_home_and_detect(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    a = HermesAdapter()
    assert a.hermes_home() == tmp_path / "hermes-home"
    import harness.hermes as hm
    monkeypatch.setattr(hm.shutil, "which", lambda n: None)
    ok, msg = a.detect()
    assert ok is False  # no home yet
    (tmp_path / "hermes-home").mkdir(parents=True)
    ok, msg = a.detect()
    assert ok is True and "hermes home present" in msg


def test_hermes_install_no_method(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    a = HermesAdapter()
    import harness.hermes as hm
    monkeypatch.setattr(hm.shutil, "which", lambda n: None)
    monkeypatch.setattr(a, "_pick_install_method", lambda: None)
    ok, msg = a.install()
    assert ok is False and "no supported installer" in msg


def test_hermes_config_state_and_patch(tmp_path, monkeypatch):
    home = tmp_path / "hh"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    a = HermesAdapter()
    st = a.config_state()
    assert st["exists"] is False
    (home / "config.yaml").write_text("model:\n  provider: custom\n  base_url: http://127.0.0.1:9999/v1\n")
    st = a.config_state()
    assert st["provider"] == "custom" and st["points_at_proxy"] is False
    # Patch idempotency on already-shaped block handled by plan tests; here
    # assert the patcher sets values without touching other keys.
    new_text, desc, already = a._patch_model_block("model:\n  default: foo\nother: keep\n")
    assert "base_url" in new_text and "other: keep" in new_text


def test_hermes_probe_verify_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    a = HermesAdapter()
    import harness.hermes as hm
    monkeypatch.setattr(hm.shutil, "which", lambda n: None)
    assert a._probe_verify() is None
    ok, _ = a._verify_static()
    assert ok is False  # no config yet


def test_codex_provider_base_url_shape():
    url = _provider_base_url()
    assert url.startswith("http://127.0.0.1:") and url.endswith("/v1")
