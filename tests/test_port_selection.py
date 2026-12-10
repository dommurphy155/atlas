"""Tests for setup port selection (bindable-port fallback).

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_port_selection.py -v
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from setup import core  # noqa: E402


def _hold(port: int):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


class TestCanBind:
    def test_free_port_binds(self):
        s = _hold(0)  # ephemeral free port
        port = s.getsockname()[1]
        s.close()
        assert core._can_bind("127.0.0.1", port) is True

    def test_occupied_port_rejected(self):
        s = _hold(0)
        port = s.getsockname()[1]
        try:
            assert core._can_bind("127.0.0.1", port) is False
        finally:
            s.close()


class TestFindAvailablePort:
    def test_prefers_available(self):
        s = _hold(0)
        port = s.getsockname()[1]
        s.close()
        chosen, changed = core.find_available_port(port)
        assert chosen == port
        assert changed is False

    def test_falls_back_when_occupied(self):
        s = _hold(0)
        port = s.getsockname()[1]
        try:
            chosen, changed = core.find_available_port(port)
            assert chosen != port
            assert changed is True
            assert core._can_bind("127.0.0.1", chosen)
        finally:
            s.close()


class TestEnsurePorts:
    """ensure_* contract after the port-authority fix: a preferred port is
    the user's explicit choice. Occupied preferred ports are kept verbatim
    (never silently scanned aside — that desynced .env from dependent
    configs); a free preferred port is persisted. ``find_available_port``
    remains the scanning helper for callers that explicitly want a scan.
    """

    def test_occupied_preferred_is_kept_not_scanned(self, tmp_path, monkeypatch):
        # Pin env-file resolution to the tmp repo: ATLAS_ENV_FILE /
        # ATLAS_DATA_DIR are ambient on npm-style installs, and
        # core.env_file() honours them (cleanup Stage 1.3). Without this
        # pin the test would write/read a real user .env.
        monkeypatch.delenv("ATLAS_ENV_FILE", raising=False)
        monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
        monkeypatch.delenv("LISTEN_PORT", raising=False)
        monkeypatch.setenv("LISTEN_PORT", "")
        s = _hold(0)
        port = s.getsockname()[1]
        try:
            chosen, changed = core.ensure_proxy_port(tmp_path, preferred=port)
            assert chosen == port          # never silently port+1
            assert changed is False        # .env not rewritten to a stranger port
        finally:
            s.close()

    def test_free_preferred_is_persisted(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ATLAS_ENV_FILE", raising=False)
        monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
        monkeypatch.delenv("LISTEN_PORT", raising=False)
        monkeypatch.setenv("LISTEN_PORT", "")
        s = _hold(0)
        port = s.getsockname()[1]
        s.close()
        chosen, changed = core.ensure_proxy_port(tmp_path, preferred=port)
        assert chosen == port
        assert changed is True
        assert f"LISTEN_PORT={port}" in (tmp_path / ".env").read_text()