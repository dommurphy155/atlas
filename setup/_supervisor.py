
"""Shared runtime and CLI-shim helpers for Atlas setup."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import setup.core as core


def service_name(repo: Path) -> str:
    """Return the configured Atlas runtime identity."""
    return os.environ.get("ATLAS_SERVICE_NAME", core.SERVICE_NAME)


def _atlas_on_path() -> str | None:
    """Return an existing Atlas command, if one is available."""
    return shutil.which("atlas")


def _load_runtime(repo: Path):
    """Load atlas/bin/runtime.py via its unified by-path loader."""
    import importlib.util
    cached = sys.modules.get("_atlas_runtime")
    if cached is not None:
        return cached
    path = repo / "atlas" / "bin" / "runtime.py"
    spec = importlib.util.spec_from_file_location("_atlas_runtime", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load runtime from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_runtime"] = module
    spec.loader.exec_module(module)
    return module


def start_proxy(repo: Path) -> tuple[bool, str]:
    """Start the proxy through the existing runtime implementation."""
    try:
        rt = _load_runtime(repo)
        venv_py = core.venv_python(repo)
        mode, ok, message = rt.install_runtime(
            repo, venv_py, service_name(repo)
        )
        return bool(ok), f"{mode}: {message}"
    except Exception as exc:
        return False, f"Runtime start failed: {type(exc).__name__}: {exc}"


def verify_startup(repo: Path) -> tuple[bool, str]:
    """Check the status of the configured runtime."""
    try:
        rt = _load_runtime(repo)
        venv_py = core.venv_python(repo)
        runtime = rt.get_runtime(repo, venv_py, service_name(repo))
        return runtime.status()
    except Exception as exc:
        return False, f"Runtime status failed: {type(exc).__name__}: {exc}"


def uninstall_runtime(repo: Path) -> tuple[bool, str]:
    """Stop the proxy, remove runtime config AND the CLI shim.

    Previously this stopped the runtime (which for pidfile backends
    kills by PID) but left the `atlas` shim it installed pointing at a
    half-removed tree, and install.sh then fell back to a bare
    ``kill $(cat run.pid)`` with NO identity check. Now: cleanup()
    (identity-checked in each backend) plus shim removal, and callers
    must not add their own blind kill fallback.
    """
    try:
        rt = _load_runtime(repo)
        venv_py = core.venv_python(repo)
        runtime = rt.get_runtime(repo, venv_py, service_name(repo))
        runtime.cleanup()
        runtime_file = core.data_dir(repo) / "runtime.json"
        runtime_file.unlink(missing_ok=True)
        # Remove the CLI shim THIS installer placed in ~/.local/bin —
        # only when it points at this repo (never hijack another
        # install's command, mirroring make_windows_shim's guard).
        removed_shim = _remove_own_shim(repo)
        msg = "Runtime stopped; scheduled task and runtime configuration removed."
        if removed_shim:
            msg += f" Removed CLI shim: {removed_shim}."
        return True, msg
    except Exception as exc:
        return False, f"Runtime cleanup failed: {type(exc).__name__}: {exc}"


def _remove_own_shim(repo: Path) -> str | None:
    """Unlink ~/.local/bin/atlas{,.cmd} iff it references THIS repo exactly.

    Token-based match (not raw substring): the repo path must appear as
    a complete quoted argv token in the shim, so uninstalling one
    checkout cannot delete a sibling checkout's shim whose path merely
    shares a prefix (e.g. /home/u/atlas vs /home/u/atlas-fork).
    """
    bin_dir = Path.home() / ".local" / "bin"
    target = Path(repo).expanduser().resolve()
    targets = {str(target), target.as_posix()}
    removed: list[str] = []
    for name in ("atlas", "atlas.cmd"):
        shim = bin_dir / name
        if not shim.is_file():
            continue
        try:
            body = shim.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Shim lines look like: exec "<python>" "<repo>/atlas/bin/atlas" "$@"
        owned = any(
            f'"{t}/atlas/bin/atlas"' in body or f'"{t}\\atlas\\bin\\atlas"' in body
            or f"'{t}/atlas/bin/atlas'" in body
            for t in targets
        )
        if owned:
            try:
                shim.unlink()
                removed.append(str(shim))
            except OSError:
                pass
    return ", ".join(removed) if removed else None


def _shim_header() -> str:
    return "Atlas CLI - installed by the cross-platform installer."


def _shim_version() -> str:
    """CLI version stamped into shims at install time (npm/package.json).

    The stamp lets a re-run tell 'already on this version' from 'stale
    shim pointing at an older checkout' without executing the CLI.
    """
    # setup/_supervisor.py -> repo root is two levels up.
    pkg = Path(__file__).resolve().parent.parent / "npm" / "package.json"
    try:
        import json
        return str(json.loads(pkg.read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        return ""


def _shim_owns_repo(path: Path, repo: Path) -> bool:
    """True iff *path* is a shim this installer wrote for *repo* exactly.

    Token match (the repo must appear as a complete quoted argv token),
    mirroring _remove_own_shim: a sibling checkout sharing a path prefix
    (atlas vs atlas-fork) must never be mistaken for ours.
    """
    if not path.is_file():
        return False
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    target = Path(repo).expanduser().resolve()
    targets = {str(target), target.as_posix()}
    return any(
        f'"{t}/atlas/bin/atlas"' in body or f'"{t}\\atlas\\bin\\atlas"' in body
        or f"'{t}/atlas/bin/atlas'" in body
        for t in targets
    )


def _shim_stamp_ok(path: Path) -> bool:
    """True iff the shim carries the current version stamp."""
    ver = _shim_version()
    if not ver or not path.is_file():
        return False
    try:
        return f"# Atlas CLI v{ver}" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _resolve_install_dir(repo) -> Path:
    """Return the Atlas install dir as a fully-resolved absolute path.

    ``repo`` may arrive relative (or via a symlinked checkout), so anchor it
    against this file's own location before resolving.  The shim bakes this
    value in, so it must never depend on the caller's cwd or on PATHEXT-style
    lookup.  No drive letter or username is ever assumed.
    """
    return Path(repo).expanduser().resolve()


def _shim_quote(p: str | Path) -> str:
    """Quote a path for embedding in a generated shim.

    Doubles any literal ``%`` so cmd.exe does not expand it as a variable when
    the shim runs (a directory named ``%TEMP%\\atlas`` would otherwise point
    somewhere else entirely).  The caller wraps the result in double quotes,
    which is what makes spaces, ``&``, ``^`` and non-ASCII paths safe.
    """
    return str(p).replace("%", "%%")


def make_posix_shim(repo: Path, bin_dir: Path) -> tuple[bool, str]:
    """Install/update the POSIX CLI wrapper without hijacking foreign installs.

    Idempotent contract (the wizard calls this unconditionally):
      * no `atlas` on PATH           -> install fresh
      * our own shim, current stamp  -> keep (no duplicate, no rewrite)
      * our own shim, stale stamp    -> update in place
      * a foreign `atlas`            -> leave it untouched, report it
    """
    existing = _atlas_on_path()
    ver = _shim_version()
    stamp = f"# Atlas CLI v{ver}" if ver else f"# {_shim_header()}"

    if existing:
        existing_path = Path(existing)
        if _shim_owns_repo(existing_path, repo):
            if _shim_stamp_ok(existing_path):
                return True, f"Atlas CLI already installed at {existing} (v{ver}); up to date."
            # Our shim, old stamp: fall through and rewrite in place.
        else:
            return True, f"Atlas command already exists at {existing}; left untouched."

    python = core.venv_python(repo)
    target = repo / "atlas" / "bin" / "atlas"

    if not Path(python).is_file():
        return False, f"Virtual-environment Python not found: {python}"

    if not target.is_file():
        return False, f"Atlas CLI entry point not found: {target}"

    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "atlas"

    shim.write_text(
        "#!/bin/sh\n"
        f"# {_shim_header()}\n"
        f"{stamp}\n"
        f'exec "{python}" "{target}" "$@"\n',
        encoding="utf-8",
    )

    _chmodx(shim)

    # Persist ~/.local/bin on PATH across new shells / reboots.
    # Append to every rc that may exist; idempotent (skip if already present).
    _persist_posix_path(bin_dir)

    on_path = str(bin_dir) in os.environ.get("PATH", "").split(os.pathsep)
    hint = "" if on_path else f" Add {bin_dir} to PATH (or reopen a shell)."
    verb = "Updated" if existing else "Installed"
    return True, f"{verb} CLI wrapper: {shim}.{hint}"


def _persist_posix_path(bin_dir: Path) -> None:
    """Idempotently append *bin_dir* to common shell rc files so a brand-new
    shell (reopened terminal, fresh SSH session, Git Bash) can resolve
    ``atlas`` even when ``~/.local/bin`` is not already on PATH.

    Touches rc files only as appends — never rewrites.  Skipped when the path
    token already appears in the file.  macOS defaults to zsh (covers
    ``~/.zshrc`` / ``~/.zprofile``); Linux defaults to bash (covers
    ``~/.bashrc`` / ``~/.profile``); Git Bash reads ``~/.bashrc``.
    """
    line = str(bin_dir)
    for rc in (
        Path.home() / ".bashrc",
        Path.home() / ".zshrc",
        Path.home() / ".profile",
        Path.home() / ".zprofile",
    ):
        try:
            if rc.exists() and line in rc.read_text(encoding="utf-8", errors="replace"):
                continue
        except OSError:
            continue
        snippet = (
            "\n# Added by Atlas installer\n"
            f'case ":{os.pathsep}${{PATH}}{os.pathsep}:" in\n'
            f'  *":{line}:"*) ;;  # already on PATH\n'
            f'  *) export PATH="${{PATH}}{os.pathsep}{line}" ;;\n'
            "esac\n"
        )
        try:
            with rc.open("a", encoding="utf-8") as fh:
                fh.write(snippet)
        except OSError:
            pass  # best-effort


def make_windows_shim(repo, bin_dir=None):
    """Install ``atlas.cmd`` + a POSIX wrapper and register the dir on the
    *current user's* PATH.

    ``bin_dir`` is accepted for backwards compatibility but is ignored: the
    shim location must be derived from USERPROFILE here, because callers
    (install.ps1, PowerShell's ``$HOME``) resolve it differently from
    ``Path.home()`` on domain/redirected-profile machines.
    """
    install_dir = _resolve_install_dir(repo)
    python = Path(core.venv_python(install_dir))
    target = install_dir / "atlas" / "bin" / "atlas"

    if not python.is_file():
        return False, f"Virtualenv Python not found: {python}"
    if not target.is_file():
        return False, f"Atlas CLI not found: {target}"

    # Both paths are absolute + resolved, so the shim works from any cwd and
    # on any drive.  Doubling '%' keeps cmd.exe from expanding it at run time.
    py_arg = _shim_quote(python)
    target_arg = _shim_quote(target)

    home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    # A shim left behind by a *different* install (another drive, another
    # checkout, a deleted /tmp test dir) must not be silently hijacked: the
    # last installer to run would win and earlier installs would break.  Match
    # the POSIX path's behaviour (see make_posix_shim) and stand down, naming
    # the command that already owns the name. Our own shim is updated in
    # place when its version stamp is stale.
    existing_cmd = bin_dir / "atlas.cmd"
    ver = _shim_version()
    stamp = f"rem Atlas CLI v{ver}" if ver else f"rem {_shim_header()}"
    if existing_cmd.is_file():
        try:
            current = existing_cmd.read_text(encoding="utf-8", errors="replace")
        except OSError:
            current = ""
        if target_arg not in current:
            return True, (
                f"Atlas command already exists at {existing_cmd} (points at a "
                f"different install); left untouched."
            )
        if ver and f"rem Atlas CLI v{ver}" in current:
            return True, f"Atlas CLI already installed at {existing_cmd} (v{ver}); up to date."

    # --- PowerShell / cmd wrapper (atlas.cmd) ---
    # %* is deliberately UNQUOTED: quoting it ("\"%*\"") collapses every
    # argument into a single token, so `atlas restart --nvidia <model>` would
    # arrive as one argv entry.  Unquoted %* preserves argument boundaries and
    # keeps each argument's own quoting intact.
    # setlocal keeps env changes local; the resolved absolute paths mean the
    # current drive and cwd are irrelevant.
    cmd_shim = bin_dir / "atlas.cmd"
    cmd_shim.write_text(
        '@echo off\r\n'
        f'{stamp}\r\n'
        'setlocal\r\n'
        f'"{py_arg}" "{target_arg}" %*\r\n'
        'endlocal & exit /b %ERRORLEVEL%\r\n',
        encoding="utf-8",
        newline="",
    )

    # --- POSIX wrapper (atlas, no extension) for Git Bash / MSYS2 ---
    # Git Bash does not resolve .cmd files when you type a bare command,
    # so we also drop a #!/bin/sh wrapper next to the .cmd shim.
    # "$@" preserves argument boundaries exactly, including spaces and special
    # characters.  sh does not expand '%', so this uses the raw path rather
    # than the cmd-escaped one.
    posix_shim = bin_dir / "atlas"
    _posix_stamp = f"# Atlas CLI v{ver}\n" if ver else ""
    posix_shim.write_text(
        "#!/bin/sh\n"
        f"# {_shim_header()}\n"
        f"{_posix_stamp}"
        f'exec "{python}" "{target}" "$@"\n',
        encoding="utf-8",
        newline="",
    )
    try:
        _chmodx(posix_shim)
    except OSError:
        pass

    # Verify the generated cmd shim actually references this install.  A shim
    # that resolves but points elsewhere is the failure mode this whole
    # function exists to prevent, so surface it here rather than leaving the
    # user with "python: can't open file".
    try:
        written = cmd_shim.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"Could not read back {cmd_shim}: {exc}"
    if target_arg not in written:
        return False, f"Generated {cmd_shim} does not reference {target}"

    # --- Register bin_dir in the User PATH ---
    # Two writers touch this: PowerShell's [Environment]::SetEnvironmentVariable
    # (used by install.ps1) and the winreg call below. Both target the same
    # HKCU\Environment value, so normalise the compare the same way each time:
    # expand env vars, casefold, strip trailing backslashes.
    def _norm(entry: str) -> str:
        return os.path.normcase(
            os.path.normpath(os.path.expandvars(entry.strip().strip('"')))
        ).rstrip("\\")

    try:
        import winreg
    except ImportError:
        # Non-Windows-native interpreter (e.g. MSYS2/MinGW). Shims are on disk;
        # report the exact PATH edit instead of claiming a registration happened.
        return True, (
            f"Installed {cmd_shim} + {posix_shim}. This Python has no 'winreg' "
            f"module, so the user PATH was not updated. Add {bin_dir} to your "
            "user PATH to run 'atlas' from any shell."
        )

    wr: Any = winreg
    try:
        with wr.OpenKey(
            wr.HKEY_CURRENT_USER, "Environment", 0,
            wr.KEY_QUERY_VALUE | wr.KEY_SET_VALUE,
        ) as key:
            try:
                user_path, value_type = wr.QueryValueEx(key, "Path")
            except FileNotFoundError:
                user_path, value_type = "", wr.REG_EXPAND_SZ

            entries = [x.strip() for x in user_path.split(";") if x.strip()]
            target_norm = _norm(str(bin_dir))
            if any(_norm(x) == target_norm for x in entries):
                return True, (
                    f"Installed {cmd_shim} + {posix_shim}; {bin_dir} already on "
                    "the user PATH."
                )

            entries.append(str(bin_dir))
            wr.SetValueEx(key, "Path", 0, value_type, ";".join(entries))
            _broadcast_env_change()

        return True, f"Installed {cmd_shim} + {posix_shim} and registered {bin_dir} in user PATH."
    except Exception as exc:
        return False, f"Could not register Atlas in user PATH: {exc}"


def _broadcast_env_change(timeout: int = 5) -> None:
    """Broadcast WM_SETTINGCHANGE so shells opened *after* install pick up the
    new User PATH without requiring a logoff.  No-op on non-Windows.
    """
    try:
        import ctypes
        SendMessageTimeout = ctypes.windll.user32.SendMessageTimeoutW  # type: ignore[attr-defined]  # Windows-only
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SendMessageTimeout(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0,
            "Environment", 0x0002,  # SMTO_ABORTIFHUNG
            timeout, 0,
        )
    except Exception:
        pass  # best-effort


def _chmodx(path: Path) -> None:
    """Ensure the POSIX wrapper is executable."""
    mode = path.stat().st_mode
    path.chmod(
        mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )


__all__ = [
    "service_name",
    "start_proxy",
    "verify_startup",
    "uninstall_runtime",
    "make_posix_shim",
    "make_windows_shim",
]
