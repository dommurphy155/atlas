"""Atlas harness setup — configure third-party coding harnesses to use the proxy.

Each harness gets its own adapter module under ``bin/harness/``. The orchestrator
(``bin/harness/core.py``) owns the high-risk machinery — backup, atomic
write, rollback, interruption handling — once, so every adapter inherits it.

Public entry point: ``dispatch(args)`` — called from the ``atlas setup`` command.
"""
from __future__ import annotations

from .core import dispatch, HarnessAdapter, SetupError

__all__ = ["dispatch", "HarnessAdapter", "SetupError"]