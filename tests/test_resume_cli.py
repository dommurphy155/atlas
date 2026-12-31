"""Tests for `atlas resume` / `atlas --resume` (atlas/bin/resume_cli.py).

The bug: dashboard-created sessions were invisible in the harnesses'
native resume pickers (Claude entrypoint="sdk-cli", Codex
non-interactive threads, Hermes oneshot rows in state.db that Atlas
discovery never scanned), and `atlas --resume` did not exist at all.

Everything is built under tmp_path (fake home + fake repo/dashboard DB);
the real ~/.claude etc. are never touched.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import resume_cli  # noqa: E402


def _write_jsonl(path: Path, records: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


@pytest.fixture()
def fake(tmp_path):
    """Fake home with one dashboard-created session per agent, all
    started in /work/proj, plus a native Claude session elsewhere."""
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    proj = "/work/proj"

    # Claude: dashboard transcript (sdk-cli) in the cwd slug dir.
    _write_jsonl(
        home / ".claude" / "projects" / "-work-proj" / "claude-dash-1.jsonl",
        [{"type": "user", "sessionId": "claude-dash-1", "cwd": proj,
          "entrypoint": "sdk-cli",
          "message": {"role": "user", "content": "dashboard claude task"}}])
    # Claude: native interactive session in another folder.
    _write_jsonl(
        home / ".claude" / "projects" / "-elsewhere" / "claude-native-1.jsonl",
        [{"type": "user", "sessionId": "claude-native-1", "cwd": "/elsewhere",
          "entrypoint": "cli",
          "message": {"role": "user", "content": "native claude task"}}])

    # Codex: app-server/exec rollout (non-interactive originator).
    _write_jsonl(
        home / ".codex" / "sessions" / "2026" / "12" / "31"
        / "rollout-2026-12-31T00-00-00-codex-dash-1.jsonl",
        [{"type": "session_meta",
          "payload": {"id": "codex-dash-1", "cwd": proj,
                      "originator": "codex_exec", "source": "exec"}},
         {"type": "event_msg",
          "payload": {"type": "user_message",
                      "message": "dashboard codex task"}}])

    # Hermes: oneshot row in state.db (no dump file at all).
    hermes_db = home / ".hermes" / "state.db"
    hermes_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(hermes_db)
    conn.execute("CREATE TABLE sessions (id TEXT, source TEXT, cwd TEXT,"
                 " title TEXT, started_at REAL, last_activity_at REAL,"
                 " hidden INTEGER, archived INTEGER)")
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,0,0)",
                 ("local-hermesdash1", "oneshot", proj,
                  "dashboard hermes task", 1_700_000_000, 1_700_000_100))
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,1,0)",
                 ("hidden-one", "cli", proj, "hidden", 1, 2))
    conn.execute("CREATE TABLE messages (id INTEGER, session_id TEXT,"
                 " role TEXT, content TEXT, timestamp REAL)")
    conn.commit()
    conn.close()

    # OpenCode: v1 row (what `opencode run` writes) + v2 table present.
    oc_db = home / ".local" / "share" / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(oc_db)
    conn.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT,"
                 " directory TEXT, title TEXT, time_updated INTEGER,"
                 " time_archived INTEGER)")
    conn.execute("CREATE TABLE session (id TEXT, parent_id TEXT,"
                 " directory TEXT, title TEXT, time_updated INTEGER,"
                 " time_archived INTEGER)")
    conn.execute("INSERT INTO session VALUES (?,?,?,?,?,NULL)",
                 ("ses_dash1", None, proj, "dashboard opencode task",
                  1_700_000_200_000))
    conn.commit()
    conn.close()

    # Pi: per-cwd slug file.
    _write_jsonl(
        home / ".pi" / "agent" / "sessions" / "--work-proj--"
        / "2026-12-31T00-00-00_pi-dash-1.jsonl",
        [{"type": "session", "id": "pi-dash-1", "cwd": proj},
         {"type": "message",
          "message": {"role": "user", "content": "dashboard pi task"}}])

    # Dashboard DB: authoritative rows for the same sessions (titles
    # from the dashboard win; cwd is where Atlas last ran them).
    dash_db = repo / "data" / "dashboard" / "atlas.db"
    dash_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(dash_db)
    conn.execute("CREATE TABLE chat_session (id TEXT, agent TEXT,"
                 " title TEXT, cwd TEXT, agent_ref TEXT,"
                 " updated_at INTEGER)")
    for agent, ref in (("claude", "claude-dash-1"),
                       ("codex", "codex-dash-1"),
                       ("hermes", "local-hermesdash1"),
                       ("opencode", "ses_dash1"),
                       ("pi", "pi-dash-1"),
                       # Dashboard-only: native store pruned/elsewhere,
                       # still listed so it can be resumed by id.
                       ("claude", "claude-dash-only")):
        conn.execute("INSERT INTO chat_session VALUES (?,?,?,?,?,?)",
                     (f"dash-{ref}", agent, f"dash title {ref}", proj, ref,
                      1_700_000_300))
    conn.commit()
    conn.close()
    return home, repo, proj


def _discover(fake, **kw):
    home, repo, _proj = fake
    return resume_cli.discover_sessions(home=home, repo_root=repo, env={},
                                        **kw)


def test_discovers_dashboard_sessions_for_all_agents(fake):
    sessions = _discover(fake)
    by_id = {s["id"]: s for s in sessions}
    for sid in ("claude-dash-1", "codex-dash-1", "local-hermesdash1",
                "ses_dash1", "pi-dash-1", "claude-dash-only"):
        assert sid in by_id, sid
        assert by_id[sid]["source"].startswith("dashboard")
        assert by_id[sid]["cwd"] == "/work/proj"
        assert by_id[sid]["title"].startswith("dash title")
    # Native-only session still lists; hidden Hermes row does not.
    assert by_id["claude-native-1"]["source"] == "native"
    assert "hidden-one" not in by_id
    # Deduped: one entry per (agent, id), Pi keeps its file path.
    assert len(sessions) == len({(s["agent"], s["id"]) for s in sessions})
    assert by_id["pi-dash-1"]["path"].endswith("pi-dash-1.jsonl")


def test_agent_filter(fake):
    sessions = _discover(fake, agent="hermes")
    assert [s["id"] for s in sessions] == ["local-hermesdash1"]


def test_env_overrides_are_honoured(fake, tmp_path):
    home, repo, proj = fake
    moved = tmp_path / "moved-claude"
    _write_jsonl(moved / "projects" / "-work-proj" / "claude-moved.jsonl",
                 [{"type": "user", "sessionId": "claude-moved", "cwd": proj,
                   "entrypoint": "sdk-cli",
                   "message": {"role": "user", "content": "moved store"}}])
    sessions = resume_cli.discover_sessions(
        home=home, repo_root=repo,
        env={"CLAUDE_CONFIG_DIR": str(moved)}, agent="claude")
    assert "claude-moved" in {s["id"] for s in sessions}


def test_resume_argv_per_agent(fake):
    by_id = {s["id"]: s for s in _discover(fake)}
    assert resume_cli.resume_argv(by_id["claude-dash-1"], "claude") == \
        ["claude", "--resume", "claude-dash-1"]
    assert resume_cli.resume_argv(by_id["codex-dash-1"], "codex") == \
        ["codex", "resume", "--include-non-interactive", "codex-dash-1"]
    assert resume_cli.resume_argv(by_id["local-hermesdash1"], "hermes") == \
        ["hermes", "--resume", "local-hermesdash1"]
    assert resume_cli.resume_argv(by_id["ses_dash1"], "opencode") == \
        ["opencode", "--session", "ses_dash1"]
    pi_argv = resume_cli.resume_argv(by_id["pi-dash-1"], "pi")
    assert pi_argv[:2] == ["pi", "--session"]
    assert pi_argv[2].endswith("pi-dash-1.jsonl")


def test_dispatch_list_filters_to_cwd(fake, monkeypatch):
    home, repo, proj = fake
    out = io.StringIO()
    rc = resume_cli.dispatch(
        ["--list", "--cwd", proj], home=home, repo_root=repo, env={},
        stdin=io.StringIO(), stdout=out)
    assert rc == 0
    text = out.getvalue()
    assert "claude-dash-1" in text and "local-hermesdash1" in text
    assert "claude-native-1" not in text  # other folder

    out = io.StringIO()
    rc = resume_cli.dispatch(
        ["--list", "--all", "--json"], home=home, repo_root=repo, env={},
        stdin=io.StringIO(), stdout=out)
    assert rc == 0
    listed = json.loads(out.getvalue())
    assert "claude-native-1" in {s["id"] for s in listed}


def test_dispatch_id_prefix_prints_launch_command(fake, monkeypatch):
    home, repo, proj = fake
    # A claude binary must be findable for --print.
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    fake_bin = bindir / "claude"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PATH", "/nonexistent")
    out = io.StringIO()
    rc = resume_cli.dispatch(
        ["claude-dash-1", "--print"], home=home, repo_root=repo, env={},
        stdin=io.StringIO(), stdout=out)
    assert rc == 0
    payload = json.loads(out.getvalue())
    assert payload["argv"][1:] == ["--resume", "claude-dash-1"]
    assert payload["cwd"] == proj


def test_dispatch_unknown_id_is_an_error(fake):
    home, repo, _proj = fake
    rc = resume_cli.dispatch(
        ["no-such-session"], home=home, repo_root=repo, env={},
        stdin=io.StringIO(), stdout=io.StringIO())
    assert rc == 1


def test_atlas_cli_wires_resume_and_dash_resume():
    # `atlas --resume` was "unrecognized arguments"; `atlas resume`
    # did not exist. Both must dispatch to resume_cli, and the
    # SUBCOMMANDS/parser/help surface must stay in sync.
    import importlib.util
    from importlib.machinery import SourceFileLoader

    path = REPO / "atlas" / "bin" / "atlas"
    loader = SourceFileLoader("atlas_cli_resume_test", str(path))
    spec = importlib.util.spec_from_loader("atlas_cli_resume_test", loader)
    cli = importlib.util.module_from_spec(spec)
    loader.exec_module(cli)
    assert cli.SUBCOMMANDS["resume"] is cli.cmd_resume
    parser_commands = set()
    for action in cli.build_parser()._actions:
        if action.__class__.__name__ == "_SubParsersAction":
            parser_commands = set(action.choices.keys())
    assert "resume" in parser_commands
    assert "resume" in cli.HELP_TEXT and "--resume" in cli.HELP_TEXT
    assert os.path.isfile(REPO / "atlas" / "bin" / "resume_cli.py")
