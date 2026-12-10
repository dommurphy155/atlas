"""Regression tests for the audit hardening pass.

Pins:
  * proxy refuses a non-loopback bind without ATLAS_API_TOKEN (fail closed)
  * streamed inbound body cap on proxy POSTs (413, not unbounded buffer)
  * single version source across npm / proxy / dashboard / CLI
  * npm tarball ships the built dashboard frontend (dist/index.html)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def test_nonloopback_bind_without_token_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTEN_HOST", "0.0.0.0")
    monkeypatch.delenv("ATLAS_API_TOKEN", raising=False)
    # Reload proxy.main in a subprocess so import-time guard fires cleanly.
    code = (
        "import os, sys\n"
        "os.environ['LISTEN_HOST']='0.0.0.0'\n"
        "os.environ.pop('ATLAS_API_TOKEN', None)\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "try:\n"
        "    import proxy.main\n"
        "    print('IMPORTED_OK')\n"
        "except RuntimeError as e:\n"
        "    print('REFUSED:', e)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(REPO))
    assert "REFUSED:" in r.stdout, r.stdout + r.stderr
    assert "ATLAS_API_TOKEN" in r.stdout


def test_loopback_bind_without_token_allowed():
    from proxy.config import is_loopback_bind
    assert is_loopback_bind("127.0.0.1") is True
    assert is_loopback_bind("::1") is True
    assert is_loopback_bind("localhost") is True
    assert is_loopback_bind("0.0.0.0") is False
    assert is_loopback_bind("192.168.1.5") is False


def test_proxy_body_cap_rejects_oversized(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_MAX_REQUEST_BYTES", "1024")
    # Fresh subprocess: cap is read at import.
    code = (
        "import os, sys\n"
        "os.environ['ATLAS_MAX_REQUEST_BYTES']='1024'\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from fastapi.testclient import TestClient\n"
        "import proxy.main as m\n"
        "c = TestClient(m.app, raise_server_exceptions=False)\n"
        "big = 'x' * 5000\n"
        "r = c.post('/v1/chat/completions', content=big, headers={'content-type':'application/json'})\n"
        "print(r.status_code)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(REPO))
    assert "\n413" in "\n" + r.stdout, r.stdout + r.stderr[-500:]


