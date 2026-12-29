"""Config-only must not count as installed (gibliz OpenCode bug)."""
import os, stat, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "atlas" / "bin"))
from harness import core  # noqa: E402
from harness.opencode import OpenCodeAdapter  # noqa: E402
from harness.pi import PiAdapter  # noqa: E402


def _fake_bin(home, rel, name):
    d = home / rel; d.mkdir(parents=True, exist_ok=True)
    f = d / name; f.write_text("#!/bin/sh\necho 1.0\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return f


def test_binary_path_finds_per_user_install_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    oc = _fake_bin(tmp_path, ".opencode/bin", "opencode")
    assert OpenCodeAdapter().binary_path() == str(oc)
    pi = _fake_bin(tmp_path, ".local/bin", "pi")
    assert PiAdapter().binary_path() == str(pi)


def test_dispatch_installs_when_only_config_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    calls = []
    orig_install = OpenCodeAdapter.install
    def fake_install(self):
        calls.append("install")
        _fake_bin(tmp_path, ".opencode/bin", "opencode")
        return True, "installed"
    monkeypatch.setattr(OpenCodeAdapter, "install", fake_install)
    monkeypatch.setattr(core, "_load_adapter", lambda h: OpenCodeAdapter())
    assert core.dispatch(["opencode"], auto=True) == 0
    assert calls == ["install"]
    assert (tmp_path / ".config" / "opencode" / "opencode.json").is_file()
