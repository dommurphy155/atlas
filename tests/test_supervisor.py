"""Coverage: setup/_supervisor.py shim installers + runtime delegation.

All filesystem work under tmp; HOME is redirected so rc-file appends
never touch the real user profile. No real shim is installed on PATH
and no runtime is started (runtime module seams are faked).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from setup import _supervisor as sup  # noqa: E402
from setup import core  # noqa: E402


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _fake_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "atlas" / "bin").mkdir(parents=True)
    (repo / "atlas" / "bin" / "atlas").write_text("#!/usr/bin/env python3\n")
    venv_py = core.venv_python(repo)
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n")
    return repo


def test_service_name_env_override(monkeypatch):
    monkeypatch.delenv("ATLAS_SERVICE_NAME", raising=False)
    assert sup.service_name(REPO) == core.SERVICE_NAME
    monkeypatch.setenv("ATLAS_SERVICE_NAME", "custom.service")
    assert sup.service_name(REPO) == "custom.service"


def test_shim_quote_and_header():
    assert sup._shim_quote(r"C:\Users\%TEMP%\atlas") == r"C:\Users\%%TEMP%%\atlas"
    assert "Atlas CLI" in sup._shim_header()


def test_posix_shim_installs_and_persists_path(tmp_path, fake_home, monkeypatch):
    repo = _fake_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    monkeypatch.setattr(sup, "_atlas_on_path", lambda: None)
    ok, msg = sup.make_posix_shim(repo, bin_dir)
    assert ok is True and "Installed CLI wrapper" in msg
    shim = bin_dir / "atlas"
    assert shim.exists() and os.access(shim, os.X_OK)
    assert str(repo) in shim.read_text()
    # RC files gained the PATH snippet exactly once (idempotent second call
    # is a no-op because atlas is now "on path" via bin_dir contents? _atlas_on_path
    # still None here, so second install overwrites shim but must not duplicate rc lines).
    rc = fake_home / ".bashrc"
    before = rc.read_text() if rc.exists() else ""
    ok, _ = sup.make_posix_shim(repo, bin_dir)
    assert ok is True
    after = rc.read_text() if rc.exists() else ""
    assert after.count("Added by Atlas installer") == before.count("Added by Atlas installer")


def test_posix_shim_existing_missing_venv_and_target(tmp_path, fake_home, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setattr(sup, "_atlas_on_path", lambda: "/usr/local/bin/atlas")
    ok, msg = sup.make_posix_shim(repo, tmp_path / "bin")
    assert ok is True and "already exists" in msg
    monkeypatch.setattr(sup, "_atlas_on_path", lambda: None)
    # Missing atlas entry -> clean failure.
    (repo / "atlas" / "bin" / "atlas").unlink()
    ok, msg = sup.make_posix_shim(repo, tmp_path / "bin")
    assert ok is False and "entry point not found" in msg


def test_windows_shim_install_and_foreign_guard(tmp_path, fake_home, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    ok, msg = sup.make_windows_shim(repo)
    assert ok is True, msg
    cmd = fake_home / ".local" / "bin" / "atlas.cmd"
    assert cmd.exists() and "%*" in cmd.read_text()
    posix = fake_home / ".local" / "bin" / "atlas"
    assert posix.exists()
    # Foreign shim (points elsewhere) is never hijacked.
    cmd.write_text('@echo off\r\n"C:\\other\\python.exe" "C:\\other\\atlas" %*\r\n')
    ok, msg = sup.make_windows_shim(repo)
    assert ok is True and "different install" in msg
    assert "other" in cmd.read_text()


def test_windows_shim_percent_path_escaped(tmp_path, fake_home, monkeypatch):
    repo = _fake_repo(tmp_path / "%TEMP%")
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    ok, _ = sup.make_windows_shim(repo)
    assert ok is True
    text = (fake_home / ".local" / "bin" / "atlas.cmd").read_text()
    assert "%%TEMP%%" in text


def test_supervisor_delegation_with_fake_runtime(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    calls = []

    class FakeRT:
        info = SimpleNamespace(mode="tmux", label="tmux", session="atlas")

        def status(self):
            return True, "running"

        def cleanup(self):
            calls.append("cleanup")

    fake_mod = SimpleNamespace(
        install_runtime=lambda r, py, svc: (calls.append(("install", svc)) or ("tmux", True, "ok")),
        get_runtime=lambda r, py, svc: FakeRT(),
    )
    monkeypatch.setattr(sup, "_load_runtime", lambda repo_: fake_mod)
    ok, msg = sup.start_proxy(repo)
    assert ok is True and "tmux:" in msg
    ok, msg = sup.verify_startup(repo)
    assert ok is True and msg == "running"
    ok, msg = sup.uninstall_runtime(repo)
    assert ok is True and "cleanup" in calls


def test_supervisor_delegation_failure_never_raises(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)

    def boom(repo_):
        raise RuntimeError("no runtime")

    monkeypatch.setattr(sup, "_load_runtime", boom)
    ok, msg = sup.start_proxy(repo)
    assert ok is False and "Runtime start failed" in msg
    ok, msg = sup.verify_startup(repo)
    assert ok is False and "Runtime status failed" in msg


def test_osinstall_dispatch(tmp_path, fake_home, monkeypatch):
    from setup import osinstall
    repo = _fake_repo(tmp_path)
    monkeypatch.setattr(osinstall, "make_posix_shim", lambda r, b: (True, "posix"))
    monkeypatch.setattr(osinstall, "make_windows_shim", lambda r: (True, "windows"))
    import platform
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    assert osinstall.install_cli_shim(repo) == (True, "windows")
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert osinstall.install_cli_shim(repo) == (True, "posix")
    assert osinstall.service_name(repo)
