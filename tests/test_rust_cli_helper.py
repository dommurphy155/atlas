"""Compatibility tests for the Rust CLI helper checkpoint (phase 3).

Contract under test (rust/README.md): flag off = pure Python and no
process is spawned; flag on + healthy helper = identical listings to
the Python scan; flag on + missing/garbage/fallback helper = automatic
Python fallback with identical listings. The real-binary tests build
the stdlib-only crate when cargo is available and skip otherwise (an
Atlas install without cargo is fully supported).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.api.services.chat import discovery  # noqa: E402
from dashboard.api.services.chat.discovery_pkg import claude as claude_pkg  # noqa: E402
from dashboard.api.services.chat.discovery_pkg import codex as codex_pkg  # noqa: E402
from dashboard.api.services.chat.discovery_pkg import pi as pi_pkg  # noqa: E402
from dashboard.api.services.chat.discovery_pkg import rust_cli  # noqa: E402


def _write_jsonl(path: Path, records: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv(rust_cli.FLAG_ENV, raising=False)
    monkeypatch.delenv(rust_cli.BIN_ENV, raising=False)
    return tmp_path


def _seed_claude(home: Path) -> None:
    projects = home / ".claude" / "projects"
    _write_jsonl(
        projects / "-root-atlas" / "sess-1.jsonl",
        [
            {"type": "queue-operation", "timestamp": "2026-01-01T09:00:00Z"},
            "not json at all",
            {
                "type": "user",
                "timestamp": "2026-01-01T10:00:00.000Z",
                "cwd": "/root/atlas",
                "message": {
                    "role": "user",
                    "content": "<command-name>/clear</command-name>",
                },
            },
            {
                "type": "user",
                "isSidechain": True,
                "timestamp": "2026-01-01T10:00:01Z",
                "cwd": "/root/atlas",
                "message": {"role": "user", "content": "sidechain prompt"},
            },
            {
                "type": "user",
                "timestamp": "2026-01-01T10:00:02Z",
                "cwd": "/root/atlas",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Fix the flaky " + "é" * 100},
                        {"type": "tool_result", "content": "ignored"},
                    ],
                },
            },
            {
                "type": "assistant",
                "timestamp": 1767261700,
                "message": {"role": "assistant", "content": "on it"},
            },
        ],
    )
    _write_jsonl(projects / "-tmp-scratch" / "sess-empty.jsonl", [])
    os.utime(
        projects / "-tmp-scratch" / "sess-empty.jsonl",
        (1_650_000_000, 1_650_000_000),
    )
    # >2 MiB transcript: title/cwd in the head, newest activity only in
    # the seek-read tail (partial first tail line must be dropped).
    filler = {
        "type": "assistant",
        "timestamp": "2026-01-02T10:00:00Z",
        "message": {"role": "assistant", "content": "x" * 1000},
    }
    _write_jsonl(
        projects / "-root-big" / "sess-big.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-01-02T09:00:00Z",
                "cwd": "/root/big",
                "message": {"role": "user", "content": "Big session title"},
            },
            *([filler] * 2600),
            {
                "type": "assistant",
                "timestamp": "2026-01-03T10:00:00Z",
                "message": {"role": "assistant", "content": "last"},
            },
        ],
    )


def _seed_codex(home: Path) -> None:
    sessions = home / ".codex" / "sessions" / "2026" / "01" / "01"
    _write_jsonl(
        sessions / "rollout-2026-01-01-abc.jsonl",
        [
            {
                "timestamp": "2026-01-01T10:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": "abc", "cwd": "/root/atlas"},
            },
            {
                "timestamp": "2026-01-01T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "dev prompt"}],
                },
            },
            {
                "timestamp": "2026-01-01T10:00:02Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "hello codex"},
            },
            {
                "timestamp": "2026-01-01T10:00:09Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hi"}],
                },
            },
        ],
    )
    _write_jsonl(
        home / ".codex" / "session_index.jsonl",
        [
            {"id": "abc", "thread_name": "First name"},
            {"id": "abc", "thread_name": "Renamed thread"},
            {"session_id": "zzz", "title": "  spaced   out "},
        ],
    )


def _seed_pi(home: Path) -> None:
    root = home / ".pi" / "agent" / "sessions"
    _write_jsonl(
        root / "--root-atlas--" / "2026-01-01_pi-1.jsonl",
        [
            {
                "type": "session",
                "id": "pi-1",
                "cwd": "/root/atlas",
                "timestamp": "2026-01-01T10:00:00Z",
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T10:00:03Z",
                "message": {"role": "user", "content": "hello pi"},
            },
        ],
    )
    _write_jsonl(
        root / "--root-atlas--" / "no-sid.jsonl",
        [{"type": "message", "message": {"role": "user", "content": "x"}}],
    )


def _seed_all(home: Path) -> None:
    _seed_claude(home)
    _seed_codex(home)
    _seed_pi(home)


# ---------------------------------------------------------------------------
# Flag / fallback contract (no real binary needed)
# ---------------------------------------------------------------------------


def test_flag_off_spawns_nothing(fake_home, monkeypatch):
    _seed_all(fake_home)

    def boom(*a, **k):
        raise AssertionError("process spawned while flag off")

    monkeypatch.setattr(rust_cli.subprocess, "run", boom)
    assert rust_cli.enabled() is False
    assert rust_cli.meta_batch("claude", [(fake_home / "x.jsonl", "-x")]) is None
    assert rust_cli.codex_index(fake_home / "index.jsonl") is None
    # Listing still works, pure Python.
    assert discovery.discover("claude")
    assert discovery.discover("codex")
    assert discovery.discover("pi")


def _fake_binary(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-helper"
    script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    "body",
    [
        "print('garbage, not json')",
        "import sys; sys.exit(3)",
        # Right JSON, wrong shape.
        "import sys; [print('{\"nope\": 1}') for _ in sys.stdin]",
        # Helper's own cannot-guarantee-parity marker.
        "import sys; [print('{\"__fallback__\": true}') for _ in sys.stdin]",
        # Wrong row count.
        "print('null')",
    ],
)
def test_bad_helper_falls_back_to_python(fake_home, monkeypatch, body):
    _seed_all(fake_home)
    expected = {a: discovery.discover(a) for a in ("claude", "codex", "pi")}
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(_fake_binary(fake_home, body)))
    for agent in ("claude", "codex", "pi"):
        assert discovery.discover(agent) == expected[agent]


def test_missing_binary_falls_back_to_python(fake_home, monkeypatch):
    _seed_all(fake_home)
    expected = discovery.discover("claude")
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(fake_home / "no-such-helper"))
    assert discovery.discover("claude") == expected


def test_rust_workspace_is_stdlib_only():
    crate = (REPO / "rust/crates/atlas-cli-helper/Cargo.toml").read_text()
    assert not any(
        line.strip() == "[dependencies]" for line in crate.splitlines()
    )
    workspace = (REPO / "rust/Cargo.toml").read_text()
    assert "atlas-cli-helper" in workspace
    build = (REPO / "scripts/build_rust_sidecars.sh").read_text()
    assert "atlas-cli-helper" in build
    assert "atlas-voice-sidecar" in build


def test_build_script_without_cargo_keeps_python():
    env = dict(os.environ, CARGO="/nonexistent/cargo")
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/build_rust_sidecars.sh")],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "Python fallback" in proc.stdout


# ---------------------------------------------------------------------------
# Real binary parity
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def helper_binary() -> Path:
    for candidate in (
        REPO / "rust/bin/atlas-cli-helper",
        REPO / "rust/target/release/atlas-cli-helper",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")
    if not Path(cargo).is_file():
        pytest.skip("no cargo and no prebuilt atlas-cli-helper")
    proc = subprocess.run(
        [
            cargo,
            "build",
            "--release",
            "--offline",
            "--manifest-path",
            str(REPO / "rust/Cargo.toml"),
            "-p",
            "atlas-cli-helper",
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    binary = REPO / "rust/target/release/atlas-cli-helper"
    assert binary.is_file()
    return binary


@pytest.fixture()
def rust_on(fake_home, monkeypatch, helper_binary):
    _seed_all(fake_home)
    expected = {a: discovery.discover(a) for a in ("claude", "codex", "pi")}
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(helper_binary))
    return expected


def test_real_helper_identical_listings(rust_on):
    for agent in ("claude", "codex", "pi"):
        assert discovery.discover(agent) == rust_on[agent], agent


def test_real_helper_meta_matches_python_per_file(fake_home, monkeypatch, helper_binary):
    _seed_all(fake_home)
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(helper_binary))

    claude_files = claude_pkg._claude_files()
    rows = rust_cli.meta_batch("claude", claude_files)
    assert rows is not None
    assert rows == [claude_pkg._claude_meta(p, slug) for p, slug in claude_files]

    codex_files = codex_pkg._codex_files()
    rows = rust_cli.meta_batch("codex", [(p, "") for p in codex_files])
    assert rows == [codex_pkg._codex_meta(p) for p in codex_files]

    pi_files = pi_pkg._pi_files()
    rows = rust_cli.meta_batch("pi", [(p, "") for p in pi_files])
    assert rows is not None
    assert rows == [
        (pi_pkg._pi_meta(p) if _pi_meta_ok(p) else None) for p in pi_files
    ]

    index_path = fake_home / ".codex" / "session_index.jsonl"
    assert rust_cli.codex_index(index_path) == {
        "abc": "Renamed thread",
        "zzz": "spaced out",
    }


def _pi_meta_ok(path: Path) -> bool:
    try:
        pi_pkg._pi_meta(path)
        return True
    except Exception:
        return False


def test_real_helper_unreadable_and_missing_match_python(
    fake_home, monkeypatch, helper_binary
):
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(helper_binary))
    missing = fake_home / "gone.jsonl"
    directory = fake_home / "a-dir.jsonl"
    directory.mkdir()
    for agent, python_meta in (
        ("claude", lambda p: claude_pkg._claude_meta(p, "-x")),
        ("codex", codex_pkg._codex_meta),
    ):
        rows = rust_cli.meta_batch(agent, [(missing, "-x"), (directory, "-x")])
        assert rows == [python_meta(missing), python_meta(directory)] == [None, None]


def test_exotic_input_falls_back_but_stays_identical(
    fake_home, monkeypatch, helper_binary
):
    """Lone surrogates / invalid UTF-8: helper declines, Python answers."""
    projects = fake_home / ".claude" / "projects" / "-root-atlas"
    projects.mkdir(parents=True)
    # Lone surrogate escape in the title: Python keeps it, Rust cannot.
    (projects / "surrogate.jsonl").write_text(
        '{"type":"user","timestamp":"2026-01-01T10:00:00Z","cwd":"/root",'
        '"message":{"role":"user","content":"bad \\ud800 title"}}\n',
        encoding="utf-8",
    )
    # Invalid UTF-8 bytes inside the title string.
    (projects / "bytes.jsonl").write_bytes(
        b'{"type":"user","timestamp":"2026-01-01T11:00:00Z","cwd":"/root",'
        b'"message":{"role":"user","content":"bad \xff bytes"}}\n'
    )
    expected = discovery.discover("claude")
    assert len(expected) == 2
    monkeypatch.setenv(rust_cli.FLAG_ENV, "1")
    monkeypatch.setenv(rust_cli.BIN_ENV, str(helper_binary))
    # Whole batch declines to Python, listing is still identical.
    assert rust_cli.meta_batch("claude", claude_pkg._claude_files()) is None
    assert discovery.discover("claude") == expected
