"""Atlas runtime subpackage (split from the former 1,657-line runtime.py).

Modules:
  base      — data-dir/env resolution, environment detection, the Runtime
              protocol, shared helpers (TailLogsMixin, _run_quiet, ...)
  systemd   — SystemdRuntime (env-gated system unit) + SystemdUserRuntime
  tmux      — TmuxRuntime
  nohup     — NohupRuntime (POSIX fallback)
  manual    — ManualRuntime (last resort)
  launchd   — LaunchdRuntime (macOS)
  windows   — WindowsRuntime (Task Scheduler)
  factory   — persistence (data/runtime.json), candidate ordering,
              install-with-fallback, build_runtime/get_runtime

``atlas/bin/runtime.py`` re-exports this surface for by-path loaders;
import paths are the contract, module layout is an implementation detail.
"""
from __future__ import annotations

from .base import (
    CREATE_BREAKAWAY_FROM_JOB,
    TMUX_BINARIES,
    OSFamily,
    Runtime,
    RuntimeEnv,
    RuntimeInfo,
    RuntimeMode,
    ServiceSpec,
    proxy_service_spec,
    TailLogsMixin,
    _find_tmux,
    _popen_detached,
    _run_quiet,
    _tail_text,
    data_dir,
    data_dir_override,
    detect_env,
    detect_os,
    env_file_path,
    env_file_port,
    load_runtime,
    proxy_launch_env,
    shlex_quote,
)
from .factory import (
    HEALTH_POLL_S,
    HEALTH_TIMEOUT_S,
    RUNTIME_FILE_NAME,
    _candidate_modes,
    _health_url,
    _mode_usable,
    _runtime_path,
    _runtime_paths,
    _systemd_system_installed,
    build_runtime,
    check_health,
    get_runtime,
    install_runtime,
    load_runtime_choice,
    save_runtime_choice,
)
from .launchd import LaunchdRuntime
from .manual import ManualRuntime
from .nohup import NohupRuntime
from .systemd import (
    ALLOW_SYSTEM_SYSTEMD_ENV,
    SystemdRuntime,
    SystemdUserRuntime,
    _system_systemd_allowed,
)
from .tmux import TmuxRuntime
from .windows import WindowsRuntime, run_powershell_local

__all__ = [
    "CREATE_BREAKAWAY_FROM_JOB", "TMUX_BINARIES", "OSFamily", "Runtime",
    "RuntimeEnv", "RuntimeInfo", "RuntimeMode", "ServiceSpec",
    "proxy_service_spec", "TailLogsMixin",
    "data_dir", "data_dir_override", "detect_env", "detect_os",
    "env_file_path", "env_file_port", "load_runtime", "proxy_launch_env",
    "shlex_quote",
    "HEALTH_POLL_S", "HEALTH_TIMEOUT_S", "RUNTIME_FILE_NAME",
    "build_runtime", "check_health", "get_runtime", "install_runtime",
    "load_runtime_choice", "save_runtime_choice",
    "LaunchdRuntime", "ManualRuntime", "NohupRuntime",
    "ALLOW_SYSTEM_SYSTEMD_ENV", "SystemdRuntime", "SystemdUserRuntime",
    "TmuxRuntime", "WindowsRuntime", "run_powershell_local",
    "_find_tmux", "_popen_detached", "_run_quiet", "_tail_text",
    "_candidate_modes", "_health_url", "_mode_usable", "_runtime_path",
    "_runtime_paths", "_systemd_system_installed", "_system_systemd_allowed",
]
