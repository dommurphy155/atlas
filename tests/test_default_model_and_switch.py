"""Tests for default-model and provider-switch path consistency.

Guards two bugs:
  1. Fresh installs defaulted to an invalid Qwen image model. The default is
     now openrouter + nvidia/nemotron-3-ultra-550b-a55b:free.
  2. `atlas switch` wrote runtime_provider.json to repo/data while the npm
     proxy reads ~/.atlas/data (ATLAS_DATA_DIR) — so switches never applied.
     switch.py must honour ATLAS_DATA_DIR, matching proxy.config.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_default_model_and_switch.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))


def _fresh_config(tmp_path, monkeypatch):
    """Import proxy.config with a clean data dir and no model env overrides."""
    for var in ("ATLAS_OPENROUTER_MODEL", "OPENROUTER_MODEL", "ATLAS_PROVIDER",
                "ATLAS_DATA_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
    import importlib
    import proxy.config as cfg
    importlib.reload(cfg)
    return cfg


@pytest.fixture(autouse=True)
def _restore_config_modules():
    """Reload proxy.config/switch after each test so module-level reloads in
    this file don't pollute other test modules (e.g. the canary test, which
    reads SYSTEM_PROMPT_OVERRIDE at import time)."""
    import importlib
    yield
    for name in ("proxy.config", "switch"):
        try:
            importlib.reload(importlib.import_module(name))
        except Exception:
            pass


class TestDefaultModel:
    def test_fresh_default_is_openrouter_nemotron(self, tmp_path, monkeypatch):
        cfg = _fresh_config(tmp_path, monkeypatch)
        assert cfg.PROVIDER == "openrouter"
        assert cfg.get_default_model() == "nvidia/nemotron-3-ultra-550b-a55b:free"

    def test_no_qwen_default_anywhere(self):
        """The invalid Qwen image model must not appear as a default in source."""
        hits = []
        for py in (REPO / "proxy").rglob("*.py"):
            if "__pycache__" in str(py):
                continue
            if "Qwen/Qwen-Image-2512" in py.read_text(encoding="utf-8", errors="replace"):
                hits.append(str(py))
        assert hits == [], f"Qwen default still present in: {hits}"


class TestSwitchPathConsistency:
    def test_switch_writes_to_atlas_data_dir(self, tmp_path, monkeypatch):
        """switch.py must write runtime_provider.json under ATLAS_DATA_DIR."""
        monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
        import importlib
        import switch as sw
        importlib.reload(sw)
        expected = tmp_path / "proxy_data" / "runtime_provider.json"
        assert sw.RUNTIME_PROVIDER_FILE == expected

    def test_switch_write_is_read_by_proxy(self, tmp_path, monkeypatch):
        """A model saved by switch is the model the proxy resolves."""
        monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
        import importlib
        import switch as sw
        importlib.reload(sw)
        sw._save_selected("openrouter", "baidu/ernie-5.5-flash-preview:free")

        import proxy.config as cfg
        importlib.reload(cfg)
        assert cfg.get_default_model() == "baidu/ernie-5.5-flash-preview:free"
        assert cfg.PROVIDER == "openrouter"

    def test_switch_default_path_github_install(self, tmp_path, monkeypatch):
        """Without ATLAS_DATA_DIR (GitHub install) switch uses repo/data."""
        monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
        import importlib
        import switch as sw
        importlib.reload(sw)
        assert sw.RUNTIME_PROVIDER_FILE == REPO / "data" / "proxy_data" / "runtime_provider.json"