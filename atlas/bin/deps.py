"""Atlas dependency self-healing — one place, every entry point.

The YogSotho failure: fresh install, `atlas tui` -> "No module named
textual", user told to pip-install by hand (and a missing `-r` made
that fail too). Never again: installers install ALL requirement files,
`atlas update` re-ensures them on every run, and `atlas tui`
auto-installs instead of dead-ending.

Requirement files are the source of truth; this module only ensures
the Atlas venv exists and satisfies them, then verifies by import.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# Every requirements file a full Atlas install needs. TUI deps are NOT
# optional in practice — `atlas tui` is a headline command.
REQUIREMENT_FILES = ("requirements.txt", "requirements-tui.txt")

# Import probe: one representative module per surface. If any fails the
# install is broken, whatever pip claimed.
PROBE_MODULES = ("fastapi", "uvicorn", "httpx", "orjson", "rich",
                 "argon2", "cryptography", "textual")


class DepsError(Exception):
    """Dependency ensure failed; message is user-facing."""


def venv_python(repo_root: Path) -> Path:
    return repo_root / ".venv" / ("Scripts" if os.name == "nt" else "bin") / \
        ("python.exe" if os.name == "nt" else "python")


def ensure_venv(repo_root: Path) -> Path:
    """Return Atlas venv python, creating the venv if missing/broken."""
    py = venv_python(repo_root)
    if py.is_file():
        return py
    r = subprocess.run([sys.executable, "-m", "venv", str(repo_root / ".venv")],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not py.is_file():
        raise DepsError(
            "could not create Atlas venv (.venv): "
            f"{(r.stderr or r.stdout).strip()[-300:]}")
    # Some minimal Pythons create a venv without pip.
    subprocess.run([str(py), "-m", "ensurepip", "--upgrade"],
                   capture_output=True, text=True, timeout=300)
    return py


def probe(py: Path | str) -> tuple[bool, str]:
    """(ok, detail): can this interpreter import every Atlas surface?"""
    code = ("import importlib,sys\n"
            "missing=[]\n"
            f"for m in {PROBE_MODULES!r}:\n"
            "    try: importlib.import_module(m)\n"
            "    except Exception as e: missing.append(f'{m}: {e}')\n"
            "print('; '.join(missing)); sys.exit(1 if missing else 0)\n")
    try:
        r = subprocess.run([str(py), "-c", code], capture_output=True,
                           text=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def pip_install(repo_root: Path, py: Path) -> None:
    """pip install every requirement file into the venv. Raises DepsError."""
    args = [str(py), "-m", "pip", "install", "--quiet", "--no-input"]
    for name in REQUIREMENT_FILES:
        req = repo_root / name
        if req.is_file():
            args += ["-r", str(req)]
    r = subprocess.run(args, cwd=str(repo_root), capture_output=True,
                       text=True, timeout=900)
    if r.returncode != 0:
        raise DepsError(
            "pip install failed: "
            f"{(r.stderr or r.stdout).strip()[-400:]}\n"
            f"Retry manually: {py} -m pip install "
            + " ".join(f"-r {n}" for n in REQUIREMENT_FILES))


def ensure_deps(repo_root: Path, *, always_install: bool = False,
                log=lambda msg: None) -> list[str]:
    """Heal the install: venv + all deps + import verification.

    always_install=True (atlas update): run pip every time so version
    drift/broken metadata heals even when imports happen to pass; a pip
    failure (e.g. offline) is only fatal if the probe also fails.
    Default: install only when the probe fails (atlas tui fast path).
    Returns steps taken. Raises DepsError when still broken.
    """
    steps: list[str] = []
    existed = venv_python(repo_root).is_file()
    py = ensure_venv(repo_root)
    if not existed:
        steps.append("venv created")
    ok, detail = probe(py)
    if always_install or not ok:
        log("installing dependencies (requirements.txt + requirements-tui.txt)")
        try:
            pip_install(repo_root, py)
            steps.append("python deps installed")
        except DepsError:
            ok2, detail2 = probe(py)
            if not ok2:
                raise
            steps.append("pip failed but deps import OK (offline?) — kept")
            return steps
        ok, detail = probe(py)
        if not ok:
            raise DepsError(f"dependencies still broken after install: {detail}")
    return steps
