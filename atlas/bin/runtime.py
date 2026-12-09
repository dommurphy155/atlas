"""Compatibility shim — the runtime implementation lives in runtime_pkg/.

Every loader in the tree (atlas CLI, ports_cli, setup/_supervisor, the
dashboard's runtime_service) loads ``atlas/bin/runtime.py`` by file path
via ``runtime.load_runtime()``/spec_from_file_location. This shim keeps
that contract while the implementation sits in focused submodules:

  runtime_pkg/base.py      — env detection, protocol, shared helpers
  runtime_pkg/systemd.py   — system + user systemd
  runtime_pkg/tmux.py      — tmux
  runtime_pkg/nohup.py     — nohup fallback
  runtime_pkg/manual.py    — manual last resort
  runtime_pkg/launchd.py   — macOS launchd
  runtime_pkg/windows.py   — Windows Task Scheduler
  runtime_pkg/factory.py   — persistence, candidates, install, get/build

Selection priority (auto-detected at install; persisted choice honoured
when still usable — see runtime_pkg/factory.get_runtime):
  Linux:   systemd-user -> tmux -> nohup
  macOS:   launchd -> tmux -> nohup
  Windows: scheduled-task (detached process + logon task)
  System-level systemd is opt-in only (ATLAS_ALLOW_SYSTEM_SYSTEMD=1 plus
  a pre-installed unit); auto-detection never offers it.
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from runtime_pkg import *  # noqa: F401,F403,E402
from runtime_pkg import __all__  # noqa: E402,F401

# Private helpers the old single-module surface exposed (tests and
# internal callers patch/use them): re-export so the shim is a true
# drop-in replacement for the former runtime.py.
from runtime_pkg.base import _find_tmux, _popen_detached, _run_quiet, _tail_text  # noqa: E402,F401
from runtime_pkg.factory import (  # noqa: E402,F401
    _candidate_modes,
    _health_url,
    _mode_usable,
    _runtime_path,
    _runtime_paths,
    _systemd_system_installed,
)
from runtime_pkg.systemd import _system_systemd_allowed  # noqa: E402,F401
