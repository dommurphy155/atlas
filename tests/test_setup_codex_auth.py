"""Tests for Codex auth handling in `atlas setup codex`.

Root cause being guarded (verified on codex-cli 0.172.0):
  A provider with `env_key` reads the key ONLY from that env var and ignores
  ~/.codex/auth.json → fresh shell fails "Missing environment variable".
  The fix: omit env_key and write auth.json with the dummy key.

These tests assert the generated config has NO env_key and DOES write a
correct auth.json, and that machine-specific settings are never copied.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_setup_codex_auth.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "atlas" / "bin"))

from harness import core  # noqa: E402
from harness.codex import (  # noqa: E402
    CodexAdapter,
    ATLAS_DUMMY_KEY,
    _provider_block,
    _PROVIDER_ID,
)


@pytest.fixture(autouse=True)
def _pin_listen_port(monkeypatch):
    # The adapter resolves base_url from LISTEN_PORT at call time; pin
    # the default so an earlier test that sets the env var (see
    # setup.core.ensure_proxy_port) cannot leak an ephemeral port in.
    monkeypatch.setenv("LISTEN_PORT", "8788")
    yield


@pytest.fixture
def codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    return tmp_path


class TestProviderBlock:
    def test_no_env_key_in_generated_provider(self):
        """The provider block must NOT contain env_key (the bug)."""
        block = _provider_block(_PROVIDER_ID)
        assert "env_key" not in block
        assert "base_url" in block
        assert "wire_api" in block
        assert "responses" in block

    def test_provider_block_values(self):
        block = _provider_block(_PROVIDER_ID)
        assert "http://127.0.0.1:8788/v1" in block
        assert "requires_openai_auth = false" in block


class TestAuthJson:
    def test_writes_auth_json_with_dummy_key(self, codex_home):
        adapter = CodexAdapter()
        result = adapter.inspect_and_plan()
        auth_changes = [c for c in result.changes if c.path.name == "auth.json"]
        assert len(auth_changes) == 1
        data = json.loads(auth_changes[0].new_content)
        assert data == {"auth_mode": "apikey", "OPENAI_API_KEY": ATLAS_DUMMY_KEY}

    def test_auth_json_mode_is_0600(self, codex_home):
        adapter = CodexAdapter()
        result = adapter.inspect_and_plan()
        auth = next(c for c in result.changes if c.path.name == "auth.json")
        assert auth.mode == 0o600

    def test_no_env_notes_emitted(self, codex_home):
        """We no longer tell the user to export OPENAI_API_KEY."""
        adapter = CodexAdapter()
        result = adapter.inspect_and_plan()
        assert result.env_notes == []

    def test_existing_correct_auth_is_noop(self, codex_home):
        """If auth.json already has the dummy key, it is not rewritten."""
        desired = {"auth_mode": "apikey", "OPENAI_API_KEY": ATLAS_DUMMY_KEY}
        (codex_home / "auth.json").write_text(json.dumps(desired))
        adapter = CodexAdapter()
        change = adapter._auth_change(codex_home / "auth.json")
        assert change is None

    def test_existing_wrong_auth_is_replaced(self, codex_home):
        (codex_home / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{}}')
        adapter = CodexAdapter()
        change = adapter._auth_change(codex_home / "auth.json")
        assert change is not None
        assert ATLAS_DUMMY_KEY in change.new_content


class TestPreservation:
    def test_machine_specific_settings_not_copied(self, codex_home):
        """Existing model/sandbox/approval/trust must survive untouched."""
        existing = (
            'model = "gpt-6.1-sol"\n'
            'approval_policy = "never"\n'
            'sandbox_mode = "danger-full-access"\n'
            "model_reasoning_effort = \"ultra\"\n\n"
            '[projects."/root"]\ntrust_level = "trusted"\n\n'
            "[mcp_servers.foo]\ncommand = \"bar\"\n"
        )
        (codex_home / "config.toml").write_text(existing)
        adapter = CodexAdapter()
        result = adapter.inspect_and_plan()
        cfg_change = next(c for c in result.changes if c.path.name == "config.toml")
        out = cfg_change.new_content
        # Preserved verbatim
        assert 'model = "gpt-6.1-sol"' in out
        assert 'approval_policy = "never"' in out
        assert 'sandbox_mode = "danger-full-access"' in out
        assert 'model_reasoning_effort = "ultra"' in out
        assert '[projects."/root"]' in out
        assert "[mcp_servers.foo]" in out
        # Added
        assert 'model_provider = "atlas"' in out
        assert "[model_providers.atlas]" in out

    def test_resulting_toml_parses_without_env_key(self, codex_home):
        import tomllib
        adapter = CodexAdapter()
        result = adapter.inspect_and_plan()
        cfg = next(c for c in result.changes if c.path.name == "config.toml")
        parsed = tomllib.loads(cfg.new_content)
        assert parsed["model_provider"] == "atlas"
        provider = parsed["model_providers"]["atlas"]
        assert "env_key" not in provider
        assert provider["base_url"] == "http://127.0.0.1:8788/v1"