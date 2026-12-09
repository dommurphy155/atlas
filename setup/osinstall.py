"""OS-specific installer wiring — unified (formerly linux/mac/windows_setup).

The three per-OS shim modules were ~30-line re-export shells differing
only in which CLI-shim helper they called. They are one module now:
supervisor functions come straight from ``setup._supervisor`` (which
drives ``atlas/bin/runtime.py`` auto-detection: Linux systemd-user ->
tmux/nohup, macOS launchd, Windows Task Scheduler), and
``install_cli_shim`` dispatches on the host OS.

``core._os_module()`` returns THIS module; the shell installers
(install.sh/install.ps1) reach it via that single entry point, so their
inline scripts needed no changes.
"""
from __future__ import annotations

from pathlib import Path

from ._supervisor import (
    make_posix_shim,
    make_windows_shim,
    service_name,
    start_proxy,
    uninstall_runtime,
    verify_startup,
)

__all__ = [
    "install_cli_shim",
    "start_proxy",
    "verify_startup",
    "uninstall_runtime",
    "service_name",
]


def install_cli_shim(repo: Path) -> tuple[bool, str]:
    """Expose `atlas` on the user's PATH (OS-appropriate shim kind)."""
    import platform

    if platform.system().lower() in ("windows", "win32"):
        return make_windows_shim(repo)
    return make_posix_shim(repo, Path.home() / ".local" / "bin")
