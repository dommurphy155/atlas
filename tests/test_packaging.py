"""Packaging / CLI-surface regression tests (cleanup Stage 1).

Pins the three drift bugs found by the audit:
  1. The Dec-2 npm tarball missing ports_cli/tokens_cli while
     atlas/bin/atlas lazy-imports them (stale-bundle crash surface).
  2. `atlas setup`/`dashboard` advertised in HELP_TEXT and registered in
     argparse but absent from SUBCOMMANDS, so the fuzzy matcher mapped
     `setup` -> `stop` behind a default-Yes prompt.
  3. ATLAS_ENV_FILE half-wiring: ports/setup/dashboard writers hardcoded
     <repo>/.env while the dashboard read ATLAS_ENV_FILE.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_packaging.py -q
"""
from __future__ import annotations

import importlib.util
import re
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))


def _load_atlas_cli():
    """Load atlas/bin/atlas as a module without running its __main__ guard.

    The file has no .py suffix, so spec_from_file_location needs an
    explicit SourceFileLoader. The module bootstraps (and can re-exec)
    only under __main__; importing with __package__ unset mirrors that.
    """
    from importlib.machinery import SourceFileLoader
    path = REPO / "atlas" / "bin" / "atlas"
    loader = SourceFileLoader("atlas_cli_under_test", str(path))
    spec = importlib.util.spec_from_loader("atlas_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Command surface cannot drift again
# ---------------------------------------------------------------------------
class TestCommandSurface:
    def test_setup_and_dashboard_are_dispatchable(self):
        cli = _load_atlas_cli()
        assert "setup" in cli.SUBCOMMANDS
        assert "dashboard" in cli.SUBCOMMANDS
        assert cli.SUBCOMMANDS["setup"] is cli.cmd_setup
        assert cli.SUBCOMMANDS["dashboard"] is cli.cmd_dashboard

    def test_setup_never_fuzzy_matches_stop(self):
        cli = _load_atlas_cli()
        # The exact regression: `atlas setup codex` must not suggest stop.
        assert cli._fuzzy_command("setup") != "stop"

    def test_help_parser_and_dispatch_agree(self):
        cli = _load_atlas_cli()
        parser_commands = set()
        for action in cli.build_parser()._actions:
            if action.__class__.__name__ == "_SubParsersAction":
                parser_commands = set(action.choices.keys())
        assert parser_commands, "parser exposes no subcommands"
        # Every parser command (except the version spellings handled
        # pre-parse) must be dispatchable, and vice versa.
        dispatchable = set(cli.SUBCOMMANDS) - {"--version", "-v"}
        assert dispatchable == parser_commands, (
            f"dispatch/parser drift: dispatch-only={sorted(dispatchable - parser_commands)} "
            f"parser-only={sorted(parser_commands - dispatchable)}"
        )
        # Every command the help menu advertises must be dispatchable.
        advertised = set(re.findall(r"atlas\s+([a-z][a-z-]*)", cli.HELP_TEXT))
        advertised.discard("srt")  # example typo, not a command
        advertised.discard("satus")
        missing = {c for c in advertised if c not in dispatchable and c not in parser_commands}
        assert not missing, f"HELP_TEXT advertises undispatchable commands: {sorted(missing)}"


# ---------------------------------------------------------------------------
# 2. Bundled tarball contains every lazy import (when present)
# ---------------------------------------------------------------------------
class TestBundledTarball:
    def test_tarball_contains_lazy_imports(self):
        archive = REPO / "npm" / "app" / "atlas-repo.tar.gz"
        if not archive.exists():
            # npm/app/ is gitignored build output; CI builds it via
            # `npm pack`/`prepack`. Locally, run `node npm/scripts/prebuild.js`.
            import pytest
            pytest.skip("bundled tarball not built (run node npm/scripts/prebuild.js)")
        with tarfile.open(archive, "r:gz") as tf:
            names = {n.lstrip("./") for n in tf.getnames()}
        for mod in ("ports_cli.py", "tokens_cli.py", "dashboard_cli.py",
                    "runtime.py", "updater.py", "switch.py"):
            assert any(n.endswith(f"atlas/bin/{mod}") for n in names), \
                f"stale tarball: atlas/bin/{mod} missing"

    def test_tarball_checksum_manifest_matches(self):
        archive = REPO / "npm" / "app" / "atlas-repo.tar.gz"
        manifest = REPO / "npm" / "app" / "atlas-repo.sha256"
        if not archive.exists() or not manifest.exists():
            import pytest
            pytest.skip("tarball/manifest not built")
        import hashlib
        expected = manifest.read_text().strip().split()[0]
        actual = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert actual == expected


# ---------------------------------------------------------------------------
# 3. Env-file resolution is one rule everywhere
# ---------------------------------------------------------------------------
class TestEnvFileResolution:
    def test_priority_order(self, tmp_path, monkeypatch):
        from runtime import env_file_path
        repo = tmp_path / "repo"
        repo.mkdir()
        data = tmp_path / "data"

        monkeypatch.delenv("ATLAS_ENV_FILE", raising=False)
        monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
        # GitHub layout (no npm env vars): the historical <repo>/.env
        # that systemd EnvironmentFile and the dashboard both read.
        assert env_file_path(repo) == repo / ".env"

        monkeypatch.setenv("ATLAS_DATA_DIR", str(data))
        assert env_file_path(repo) == data / ".env"

        monkeypatch.setenv("ATLAS_ENV_FILE", str(tmp_path / "custom.env"))
        assert env_file_path(repo) == tmp_path / "custom.env"

    def test_ports_cli_honours_atlas_env_file(self, tmp_path, monkeypatch):
        import ports_cli
        custom = tmp_path / "envs" / ".env"
        monkeypatch.setenv("ATLAS_ENV_FILE", str(custom))
        assert ports_cli._env_file() == custom
        ports_cli._write_env_port("LISTEN_PORT", 9999)
        assert custom.exists()
        assert "LISTEN_PORT=9999" in custom.read_text()
        # And the repo .env was NOT touched by this write (previously
        # `or True` — vacuous). The repo path must differ from the
        # resolved custom path, AND no repo .env write occurred: the
        # repo file either does not exist or lacks our sentinel.
        assert ports_cli.ENV_FILE != custom
        repo_env = ports_cli.ENV_FILE
        if repo_env.exists():
            assert "LISTEN_PORT=9999" not in repo_env.read_text()

    def test_setup_core_write_env_port_honours_resolution(self, tmp_path, monkeypatch):
        from setup import core
        repo = tmp_path / "repo"
        repo.mkdir()
        custom = tmp_path / "data" / ".env"
        monkeypatch.setenv("ATLAS_ENV_FILE", str(custom))
        core.write_env_port(repo, "DASHBOARD_PORT", 18080)
        assert "DASHBOARD_PORT=18080" in custom.read_text()
        assert not (repo / ".env").exists()
