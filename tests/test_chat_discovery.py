"""Tests for read-only local session discovery (chat/discovery.py).

Run:
    cd /root/atlas && .venv/bin/python -m pytest tests/test_chat_discovery.py -q

Everything is built under ``tmp_path`` and ``Path.home`` is monkeypatched, so
the real ``~/.claude`` / ``~/.codex`` / ``~/.hermes`` are never touched.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.api.services.chat import discovery  # noqa: E402


def _user(text: str, *, sid: str, cwd: str, ts: str) -> dict:
    return {
        "type": "user",
        "sessionId": sid,
        "timestamp": ts,
        "cwd": cwd,
        "gitBranch": "main",
        "message": {"role": "user", "content": text},
    }


def _assistant(text: str, *, sid: str, cwd: str, ts: str) -> dict:
    return {
        "type": "assistant",
        "sessionId": sid,
        "timestamp": ts,
        "cwd": cwd,
        "message": {
            "role": "assistant",
            "content": [
                {"type": "text", "text": text},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            ],
        },
    }


def _write_jsonl(path: Path, records: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )
    return path


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


def test_discovers_claude_sessions_newest_first(fake_home: Path):
    projects = fake_home / ".claude" / "projects"

    old = _write_jsonl(
        projects / "-root-atlas" / "session-old.jsonl",
        [
            {"type": "queue-operation", "operation": "enqueue", "content": "x"},
            _user(
                "Fix the flaky upload test please",
                sid="session-old",
                cwd="/root/atlas",
                ts="2026-01-01T10:00:00.000Z",
            ),
            _assistant(
                "Looking at it now.",
                sid="session-old",
                cwd="/root/atlas",
                ts="2026-01-01T10:00:05.000Z",
            ),
        ],
    )
    new = _write_jsonl(
        projects / "-root-atlas-dashboard" / "session-new.jsonl",
        [
            _user(
                "Refactor the router " + "x" * 200,
                sid="session-new",
                cwd="/root/atlas/dashboard",
                ts="2026-02-02T10:00:00.000Z",
            ),
            _assistant(
                "On it.",
                sid="session-new",
                cwd="/root/atlas/dashboard",
                ts="2026-02-02T10:00:09.000Z",
            ),
        ],
    )
    empty = _write_jsonl(projects / "-tmp-scratch" / "session-empty.jsonl", [])

    os.utime(old, (1_700_000_000, 1_700_000_000))
    os.utime(new, (1_760_000_000, 1_760_000_000))
    os.utime(empty, (1_650_000_000, 1_650_000_000))

    sessions = discovery.discover("claude")

    # Ordered by the transcript's own last-record time, not the file mtime:
    # a session used from the CLI must sort by when it actually last moved.
    assert [s["id"] for s in sessions] == ["session-new", "session-old", "session-empty"]
    assert [s["updated_at"] for s in sessions] == [
        1_770_026_409,  # 2026-02-02T10:00:09Z
        1_767_261_605,  # 2026-01-01T10:00:05Z
        1_650_000_000,  # empty transcript: no records, so the mtime stands in
    ]

    first = sessions[0]
    assert first["agent"] == "claude"
    assert first["source"] == "history"
    assert first["status"] == "done"
    assert first["resumable"] is True
    assert first["cwd"] == "/root/atlas/dashboard"
    assert first["project"] == "/root/atlas/dashboard"
    assert first["title"].startswith("Refactor the router")
    assert len(first["title"]) <= discovery.TITLE_MAX

    # No user text at all -> fall back to the slug-derived project path.
    assert sessions[2]["title"] == "/tmp/scratch"

    assert set(first) == {
        "id",
        "agent",
        "title",
        "project",
        "cwd",
        "updated_at",
        "status",
        "resumable",
        "source",
    }


def test_read_history_returns_user_and_assistant_text(fake_home: Path):
    path = _write_jsonl(
        fake_home / ".claude" / "projects" / "-root-atlas" / "s1.jsonl",
        [
            _user("hello there", sid="s1", cwd="/root/atlas", ts="2026-01-01T10:00:00Z"),
            {"type": "attachment", "attachment": {"type": "environment"}},
            _assistant("hi dom", sid="s1", cwd="/root/atlas", ts="2026-01-01T10:00:01Z"),
        ],
    )
    assert path.exists()

    history = discovery.read_history("claude", "s1")

    assert [m["role"] for m in history] == ["user", "assistant"]
    assert [m["content"] for m in history] == ["hello there", "hi dom"]
    # Epoch seconds int (same shape as owned SQLite rows) - ISO strings here
    # produced "Invalid Date" in the chat UI (revamp regression).
    assert history[0]["ts"] == 1767261600
    assert isinstance(history[0]["ts"], int)


def test_read_history_unknown_session_is_empty(fake_home: Path):
    assert discovery.read_history("claude", "nope") == []
    assert discovery.read_history("bogus", "x") == []


def test_discovery_is_read_only(fake_home: Path):
    project = fake_home / ".claude" / "projects" / "-root-atlas"
    path = _write_jsonl(
        project / "s2.jsonl",
        [_user("stay put", sid="s2", cwd="/root/atlas", ts="2026-01-01T10:00:00Z")],
    )
    os.utime(path, (1_700_000_123, 1_700_000_123))

    def snapshot() -> dict:
        return {
            str(p): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in sorted(fake_home.rglob("*"))
            if p.is_file()
        }

    before = snapshot()
    discovery.discover("claude")
    discovery.discover_page("claude")
    discovery.read_history("claude", "s2")
    discovery.discover_all()
    after = snapshot()

    assert before == after


def test_malformed_lines_do_not_crash(fake_home: Path):
    path = fake_home / ".claude" / "projects" / "-root-atlas" / "s3.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                "not json at all",
                "{ broken json,",
                "",
                json.dumps([1, 2, 3]),  # valid JSON, wrong shape
                json.dumps({"type": "user", "message": "not-a-dict"}),
                json.dumps(
                    {
                        "type": "user",
                        "cwd": "/root/atlas",
                        "timestamp": "2026-01-01T10:00:00Z",
                        "message": {"role": "user", "content": "survivor"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    sessions = discovery.discover("claude")
    assert [s["id"] for s in sessions] == ["s3"]
    assert sessions[0]["title"] == "survivor"

    history = discovery.read_history("claude", "s3")
    assert history == [
        {"role": "user", "content": "survivor", "ts": 1767261600}
    ]


def test_limit_and_total_count(fake_home: Path):
    projects = fake_home / ".claude" / "projects" / "-root-atlas"
    for i in range(5):
        p = _write_jsonl(
            projects / f"s{i}.jsonl",
            [_user(f"msg {i}", sid=f"s{i}", cwd="/root/atlas", ts="2026-01-01T00:00:00Z")],
        )
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))

    page = discovery.discover_page("claude", limit=2)

    assert page["total"] == 5
    assert page["returned"] == 2
    assert [s["id"] for s in page["sessions"]] == ["s4", "s3"]
    assert len(discovery.discover("claude", limit=3)) == 3
    assert len(discovery.discover("claude")) == 5


def test_codex_session_shape(fake_home: Path):
    rollout = fake_home / ".codex" / "sessions" / "2026" / "08" / "10" / "rollout-x.jsonl"
    _write_jsonl(
        rollout,
        [
            {
                "timestamp": "2026-08-10T16:18:25.616Z",
                "type": "session_meta",
                "payload": {"session_id": "cx1", "cwd": "/root/proj"},
            },
            {
                "timestamp": "2026-08-10T16:18:25.873Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "ignore me"}],
                },
            },
            {
                "timestamp": "2026-08-10T16:18:26.000Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "build the thing"}],
                },
            },
            {
                "timestamp": "2026-08-10T16:18:27.000Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "done"}],
                },
            },
        ],
    )
    os.utime(rollout, (1_750_000_000, 1_750_000_000))

    sessions = discovery.discover("codex")
    assert len(sessions) == 1
    assert sessions[0]["id"] == "cx1"
    assert sessions[0]["title"] == "build the thing"
    assert sessions[0]["cwd"] == "/root/proj"
    assert sessions[0]["updated_at"] == 1_786_378_707

    history = discovery.read_history("codex", "cx1")
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert [m["content"] for m in history] == ["build the thing", "done"]


def test_hermes_session_shape(fake_home: Path):
    dump = {
        "timestamp": "2026-10-13T22:51:16.698156",
        "session_id": "hm1",
        "reason": "max_retries_exhausted",
        "request": {
            "method": "POST",
            "url": "http://127.0.0.1:8788/v1/chat/completions",
            "body": {
                "model": "m",
                "messages": [
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "[Workspace::v1: /root/atlas]\nWho are you"},
                    {"role": "assistant", "content": "Atlas."},
                ],
            },
        },
    }
    target = fake_home / ".hermes" / "profiles" / "atlas" / "sessions" / "dump1.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(dump), encoding="utf-8")
    os.utime(target, (1_740_000_000, 1_740_000_000))

    sessions = discovery.discover("hermes")
    assert len(sessions) == 1
    assert sessions[0]["id"] == "hm1"
    assert sessions[0]["title"] == "Who are you"
    assert sessions[0]["cwd"] == "/root/atlas"
    # The dump carries its own timestamp; that is the real activity time.
    assert sessions[0]["updated_at"] == 1_791_931_876

    history = discovery.read_history("hermes", "hm1")
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", "Who are you"),
        ("assistant", "Atlas."),
    ]


def test_direct_home_sessions_dir_for_hermes(fake_home: Path):
    target = fake_home / ".hermes" / "sessions" / "dump2.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"garbage": True}), encoding="utf-8")

    # Unexpected format: no session_id, no messages -> falls back to the stem.
    sessions = discovery.discover("hermes")
    assert [s["id"] for s in sessions] == ["dump2"]
    assert sessions[0]["title"] == "dump2"
    assert discovery.read_history("hermes", "dump2") == []


def test_missing_roots_and_garbage_files(fake_home: Path):
    assert discovery.discover("claude") == []
    assert discovery.discover("codex") == []
    assert discovery.discover("hermes") == []

    bad = fake_home / ".hermes" / "sessions" / "bad.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")

    assert discovery.discover("hermes") == []


def test_skips_claude_subagent_transcripts(fake_home: Path):
    projects = fake_home / ".claude" / "projects" / "-root-atlas"
    _write_jsonl(
        projects / "sess1.jsonl",
        [_user("real session", sid="sess1", cwd="/root/atlas", ts="2026-01-01T00:00:00Z")],
    )
    _write_jsonl(
        projects / "sess1" / "subagents" / "agent-abc.jsonl",
        [_user("child agent", sid="sess1", cwd="/root/atlas", ts="2026-01-01T00:00:00Z")],
    )

    assert [s["id"] for s in discovery.discover("claude")] == ["sess1"]


def test_harness_preamble_does_not_become_a_title(fake_home: Path):
    rollout = fake_home / ".codex" / "sessions" / "2026" / "08" / "10" / "rollout-y.jsonl"
    _write_jsonl(
        rollout,
        [
            {
                "type": "session_meta",
                "payload": {"session_id": "cx2", "cwd": "/root/proj"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>x"}],
                },
            },
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "real question"},
            },
        ],
    )

    sessions = discovery.discover("codex")
    assert sessions[0]["title"] == "real question"


def test_hermes_sessions_json_is_not_a_session(fake_home: Path):
    sessions_dir = fake_home / ".hermes" / "sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "sessions.json").write_text(
        json.dumps({"_README": "routing index", "agent:main:x": {"session_id": "1"}}),
        encoding="utf-8",
    )

    assert discovery.discover("hermes") == []


def test_unreadable_transcript_is_skipped(fake_home: Path, monkeypatch):
    good = _write_jsonl(
        fake_home / ".claude" / "projects" / "-root-atlas" / "good.jsonl",
        [_user("kept", sid="good", cwd="/root/atlas", ts="2026-01-01T00:00:00Z")],
    )
    bad = _write_jsonl(
        fake_home / ".claude" / "projects" / "-root-atlas" / "locked.jsonl",
        [_user("dropped", sid="locked", cwd="/root/atlas", ts="2026-01-01T00:00:00Z")],
    )

    real_open = discovery._open_readonly

    def fake_open(path, *args, **kwargs):
        if path.name == bad.name:
            raise PermissionError("nope")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(discovery, "_open_readonly", fake_open)
    # Rust is on by default and reads transcripts directly, bypassing
    # the simulated PermissionError above (and root ignores chmod).
    # Point the helper at a missing binary so this exercises the
    # Python fallback path the simulation targets; a genuinely
    # unreadable file is dropped by the helper too (rust tests).
    monkeypatch.setenv("ATLAS_RUST_CLI_HELPER_BIN", "/nonexistent/helper")

    sessions = discovery.discover("claude")

    assert [s["id"] for s in sessions] == ["good"]
    assert good.exists() and bad.exists()


def test_hermes_state_db_sessions_are_discovered(fake_home: Path):
    """Dashboard Hermes sessions (ACP / chat -q, source "oneshot") live
    in state.db, not in sessions/*.json dumps. Scanning only dumps made
    them invisible (cwd always ""); state.db rows must list with their
    real cwd/title and read back their transcript."""
    import sqlite3

    db = fake_home / ".hermes" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE sessions (id TEXT, source TEXT, cwd TEXT, title TEXT,"
        " started_at REAL, last_activity_at REAL, hidden INTEGER,"
        " archived INTEGER)")
    conn.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,0,0)",
        ("local-dash1", "oneshot", "/root/atlas", "dashboard hermes task",
         1_700_000_000, 1_700_000_100))
    conn.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,0,1)",
        ("archived-one", "cli", "/root", "old", 1, 2))
    conn.execute(
        "CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT,"
        " content TEXT, timestamp REAL)")
    conn.execute("INSERT INTO messages VALUES (1,'local-dash1','user',"
                 "'[Workspace::v1: /root/atlas] hello hermes',1700000000)")
    conn.execute("INSERT INTO messages VALUES (2,'local-dash1','assistant',"
                 "'hi dom',1700000001)")
    conn.commit()
    conn.close()

    sessions = discovery.discover("hermes")
    assert [s["id"] for s in sessions] == ["local-dash1"]
    assert sessions[0]["cwd"] == "/root/atlas"
    assert sessions[0]["title"] == "dashboard hermes task"
    assert sessions[0]["updated_at"] == 1_700_000_100
    assert sessions[0]["resumable"] is True

    history = discovery.read_history("hermes", "local-dash1")
    assert [m["content"] for m in history] == ["hello hermes", "hi dom"]


def test_store_env_overrides_are_honoured(fake_home: Path, monkeypatch):
    """CLAUDE_CONFIG_DIR / CODEX_HOME / HERMES_HOME relocate the native
    stores (dashboard children inherit the service env); discovery must
    scan where the sessions actually landed."""
    claude_base = fake_home / "moved-claude"
    _write_jsonl(
        claude_base / "projects" / "-root-atlas" / "moved-1.jsonl",
        [_user("moved claude", sid="moved-1", cwd="/root/atlas",
               ts="2026-01-01T10:00:00Z")])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_base))
    assert [s["id"] for s in discovery.discover("claude")] == ["moved-1"]

    codex_base = fake_home / "moved-codex"
    _write_jsonl(
        codex_base / "sessions" / "2026" / "01" / "01"
        / "rollout-2026-01-01T00-00-00-moved-2.jsonl",
        [{"timestamp": "2026-01-01T10:00:00Z", "type": "session_meta",
          "payload": {"id": "moved-2", "cwd": "/root/atlas"}}])
    monkeypatch.setenv("CODEX_HOME", str(codex_base))
    assert [s["id"] for s in discovery.discover("codex")] == ["moved-2"]
