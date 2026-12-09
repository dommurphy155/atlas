"""Shared test isolation (Stage 0 of the engineering cleanup).

Two jobs:

1. **Pre-import environment pinning.** ``dashboard.api.config`` computes
   ``DB_PATH`` from ``DASHBOARD_DATA_DIR`` at import time. pytest imports
   this conftest before any test module, so pinning a session-temp data dir
   here (instead of each test file's ``os.environ.setdefault(... "/tmp/...")``)
   makes the whole suite hermetic regardless of collection order and stops
   tests touching a shared ``/tmp`` directory.

2. **sys.path centralisation.** Test modules historically each inserted the
   repo root / ``atlas/bin`` themselves. That stays harmless, but conftest
   guarantees both are present so new test files do not need the boilerplate.

Environment *snapshotting* is left to each test's ``monkeypatch`` (the
existing pattern) — conftest only guarantees a safe, isolated starting
environment, it does not restore values between tests.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

for _p in (REPO_ROOT, REPO_ROOT / "atlas" / "bin"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Must run before any dashboard import in any test module. ``setdefault``
# preserves an explicit developer override (e.g. a sandbox run), while the
# default is a private temp dir instead of a shared world-visible /tmp path.
_SESSION_DATA_DIR = os.environ.get("DASHBOARD_DATA_DIR") or tempfile.mkdtemp(
    prefix="atlas-pytest-data-"
)
os.environ.setdefault("DASHBOARD_DATA_DIR", _SESSION_DATA_DIR)
