"""Agents-tab native sign-in: Hermes Nous / Pi Radius login flow."""
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dashboard.api.services.chat import native_models, providers, terminal


def _fake_binary(tmp_path, name):
    f = tmp_path / name
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    return str(f)


def test_login_status_only_for_hermes_and_pi(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert native_models.login_status("claude") is None
    assert native_models.login_status("opencode") is None
    st = native_models.login_status("hermes")
    assert st["provider"] == "Nous Portal"
    assert st["connected"] is False
    st = native_models.login_status("pi")
    assert st["provider"] == "Radius"
    assert st["connected"] is False


def test_connected_reads_agent_auth_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    hermes = tmp_path / ".hermes"
    hermes.mkdir()
    (hermes / "auth.json").write_text('{"providers": {"nous": {"x": 1}}}')
    assert native_models.connected("hermes") is True
    pi = tmp_path / ".pi" / "agent"
    pi.mkdir(parents=True)
    (pi / "auth.json").write_text('{"radius": {"token": "t"}}')
    assert native_models.connected("pi") is True


def test_hermes_login_restores_atlas_config(tmp_path):
    exe = _fake_binary(tmp_path, "hermes")
    with patch.object(providers, "which", return_value=exe):
        inputs = native_models.login_inputs("hermes")
    assert inputs and len(inputs) == 1
    cmd = inputs[0][1]
    assert "setup --portal" in cmd
    # config.yaml snapshot + restore around setup; auth.json untouched.
    assert 'cp -p "$cfg" "$bak"' in cmd
    assert "trap restore_cfg" in cmd
    assert "auth.json" not in cmd


def test_pi_login_launches_then_slash_login(tmp_path):
    exe = _fake_binary(tmp_path, "pi")
    with patch.object(providers, "which", return_value=exe):
        inputs = native_models.login_inputs("pi")
    assert [d for d, _ in inputs] == [0.4, 3.0]
    assert inputs[0][1].strip().endswith("pi")
    assert inputs[1][1] == "/login radius\r"


def test_login_inputs_none_when_binary_missing():
    with patch.object(providers, "which", return_value=None):
        assert native_models.login_inputs("hermes") is None
        assert native_models.login_inputs("pi") is None


def test_catalogue_connected_never_cached(tmp_path, monkeypatch):
    # Login completed in Agents tab must unlock the picker at once,
    # not after the 6h catalogue cache expires.
    monkeypatch.setenv("HOME", str(tmp_path))
    native_models._CACHE.pop("pi", None)
    assert native_models.catalogue("pi")["connected"] is False
    pi = tmp_path / ".pi" / "agent"
    pi.mkdir(parents=True)
    (pi / "auth.json").write_text('{"radius": {}}')
    assert native_models.catalogue("pi")["connected"] is True


def test_terminal_scheduled_inputs_type_in_order():
    written = []

    class FakeTerm:
        id = "t1"
        alive = True

        def write(self, data):
            written.append(data)

    terminal._schedule_inputs(FakeTerm(), [(0.01, "pi\r"),
                                            (0.03, "/login radius\r")])
    deadline = time.time() + 2
    while len(written) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert written == [b"pi\r", b"/login radius\r"]
