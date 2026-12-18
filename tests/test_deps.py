"""Deps self-healing: fresh install must never dead-end on textual."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import deps  # noqa: E402


def test_requirement_files_single():
    assert deps.REQUIREMENT_FILES == ("requirements.txt",)
    assert "textual" in deps.PROBE_MODULES


def test_ensure_deps_installs_when_probe_fails(tmp_path, monkeypatch):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").touch()
    probes = iter([(False, "textual: missing"), (True, "")])
    monkeypatch.setattr(deps, "probe", lambda py: next(probes))
    installed = []
    monkeypatch.setattr(deps, "pip_install",
                        lambda root, py: installed.append(root))
    steps = deps.ensure_deps(tmp_path)
    assert installed == [tmp_path]
    assert "python deps installed" in steps


def test_ensure_deps_creates_venv_and_always_installs(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "ensure_venv",
                        lambda root: root / ".venv" / "bin" / "python")
    monkeypatch.setattr(deps, "probe", lambda py: (True, ""))
    installed = []
    monkeypatch.setattr(deps, "pip_install",
                        lambda root, py: installed.append(1))
    deps.ensure_deps(tmp_path, always_install=True)
    assert installed == [1]  # update path: heal even when probe passes


def test_ensure_deps_loud_when_still_broken(tmp_path, monkeypatch):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").touch()
    monkeypatch.setattr(deps, "probe", lambda py: (False, "textual: missing"))
    monkeypatch.setattr(deps, "pip_install", lambda root, py: None)
    with pytest.raises(deps.DepsError, match="textual"):
        deps.ensure_deps(tmp_path)


def test_pip_install_uses_dash_r(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").touch()
    seen = {}

    class R:
        returncode = 0
        stdout = stderr = ""

    monkeypatch.setattr(deps.subprocess, "run",
                        lambda cmd, **kw: seen.update(cmd=cmd) or R())
    deps.pip_install(tmp_path, Path("/x/python"))
    cmd = seen["cmd"]
    assert cmd.count("-r") == 1
    assert any(c.endswith("requirements.txt") for c in cmd)


def test_installers_use_single_requirements():
    for rel in ("install.sh", "install.ps1", "setup/core.py",
                "npm/lib/install.js"):
        text = (REPO / rel).read_text()
        assert "requirements.txt" in text, rel
        assert "requirements-tui" not in text, rel
        assert "requirements-dev" not in text, rel
