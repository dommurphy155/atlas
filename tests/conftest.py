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

import pytest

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

# TestClient uses base_url=http://testserver but the dashboard's Host allowlist
# and cookie logic expect testserver.local when running under TestClient.
# Set these before any dashboard import so the config module picks them up.
os.environ.setdefault("DASHBOARD_ALLOWED_HOSTS", "localhost,127.0.0.1,::1,testserver,testserver.local")
# Tests run over plain HTTP; disable Secure cookie flag so TestClient sends them.
os.environ.setdefault("DASHBOARD_PUBLIC_TLS", "0")


def pytest_pyfunc_call(pyfuncitem):
    """Run ``async def test_*`` without pytest-asyncio (not a dependency)."""
    import asyncio
    import inspect

    if inspect.iscoroutinefunction(pyfuncitem.function):
        kwargs = {name: pyfuncitem.funcargs[name]
                  for name in pyfuncitem._fixtureinfo.argnames}
        asyncio.run(pyfuncitem.function(**kwargs))
        return True
    return None


@pytest.fixture()
def _db_env(tmp_path, monkeypatch):
    """Isolated dashboard DB fixture (single definition, used suite-wide).

    Previously copy-pasted into 4+ test files with subtle drift risk.
    Pins DB_PATH into tmp_path and initialises schema before the test.
    """
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    return tmp_path
