"""Compatibility tests for the Rust log-tail + vault-search helpers (phase 5).

Contract under test (rust/README.md): flags off = pure Python and no
process is spawned; on + healthy helper = identical backfill state /
vault ranking to the Python reference; on + missing/garbage/declining
helper = automatic Python fallback, still identical. The real-binary
tests build the stdlib-only crate when cargo is available (always, so a
stale rust/bin cannot masquerade as current source) and skip otherwise.
Where parity is asserted, the tests also assert the Rust path actually
ran (direct client call is not None) so a silent fallback cannot
masquerade as parity — except the decline cases, where the helper must
return its {"__fallback__": true} marker.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

from dashboard.api.services import log_service as ls  # noqa: E402
from dashboard.api.services.atlas import vault  # noqa: E402


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for env in (ls.RUST_LOG_TAIL_FLAG_ENV, ls.RUST_LOG_TAIL_BIN_ENV,
                vault.RUST_VAULT_FLAG_ENV, vault.RUST_VAULT_BIN_ENV):
        monkeypatch.delenv(env, raising=False)


@pytest.fixture(scope="session")
def helper_binary() -> Path:
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")
    if Path(cargo).is_file():
        proc = subprocess.run(
            [cargo, "build", "--release", "--offline",
             "--manifest-path", str(REPO / "rust/Cargo.toml"),
             "-p", "atlas-cli-helper"],
            capture_output=True, text=True, timeout=600,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        binary = REPO / "rust/target/release/atlas-cli-helper"
        assert binary.is_file()
        return binary
    for candidate in (REPO / "rust/bin/atlas-cli-helper",
                      REPO / "rust/target/release/atlas-cli-helper"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    pytest.skip("no cargo and no prebuilt atlas-cli-helper")


@pytest.fixture()
def frozen_wallclock(monkeypatch):
    """Pin time.time() to local midday so _wallclock is deterministic
    for both the per-line Python path and the Rust batch snapshot."""
    now = time.localtime()
    base = time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                        0, 0, 0, 0, 0, -1))
    monkeypatch.setattr(ls.time, "time", lambda: base + 12 * 3600)
    return base


# ---------------------------------------------------------------------------
# Log tail
# ---------------------------------------------------------------------------

CORPUS = [
    "11:57:05  INFO    ▶ fb34f0 OPENAI baidu/ernie-5.5:free provider=openrouter STREAM",
    "11:57:05  INFO    ▶ fb34f1 ANTHROPIC nvidia/model-x provider=nvidia",
    "11:57:05  INFO    ▶ fb34f2 KILO kilo/model STREAM extra-field",
    "11:57:05  INFO    ▶ fb34f3 customprov some/model",
    "11:57:05  INFO    ▶ fb34f4 OPENAI model-with-provider=inside/x",
    "11:57:06  INFO    req=fb34f0 key_idx=24 status=200 stream=1",
    "11:57:06  INFO    req=fb34f1 key_idx=007 status=050",
    "11:57:07  SUCCESS ✓ fb34f0 200 OPENAI/baidu/ernie-5.5:free",
    "11:57:07  SUCCESS ✓ fb34f1 OPENAI/nvidia/model-x",
    "11:57:07  INFO    ✓ fb34f2 200abc",
    "11:38:31  ERROR   ✗ REQ 36edb7",
    "11:38:31  ERROR   ✗ 36edb8 500 upstream exploded",
    "11:38:31  WARNING ⚠ 36edb9 429 slow down",
    "11:37:55  WARNING req=2b9ecc key_idx=23 upstream rejected status=429 stream=1",
    "11:37:55  WARNING req=2b9ecd key_idx=23 upstream rejected status=500 retry later",
    "11:37:55  WARNING req=2b9ece key_idx=23   ",
    "11:37:55  INFO    req=2b9ecf key_idx=3 all keys unhealthy",
    "11:38:31  ERROR   req=36edba upstream_error_body status=400 body={\"type\":\"invalid\",\"message\":\"bad field\",\"prompt\":\"secret prompt text\"}",
    "11:38:31  ERROR   req=36edbb upstream_error_body status=0500 body=not json at all",
    "11:38:31  ERROR   req=36edbc upstream_error_body status=400 body={\"message\": \"key sk-abcdefgh12345678 leaked\"}",
    "11:57:05  INFO    req=fb34f0 payload_saved /tmp/payload.json (328645 bytes)",
    "11:57:05  INFO    Authorization: Bearer abcdefgh12345678 was sent",
    "11:57:05  INFO    api_key='xyz123456' and nvapi-abcdefgh1234 here",
    "11:57:05  INFO    bearer abcdefgh12345678 bare",
    "11:57:05  INFO    authorization= bearer ",
    "11:57:05  WARN    something odd happened 12345 times deadbeefcafe",
    "11:57:05  FATAL   it died status=503",
    "11:57:05  INFO    ✗ abc123 404 not found",
    "11:57:05  INFO    health check ok",
    "not a log line at all",
    "",
    "   ",
    "11:57:05  INFO",
    "11:57:05  INFO    ",
    "99:99:99  INFO    ▶ abcdef OPENAI m/x STREAM",
    "11:57:05  INFO    ▶ abc OPENAI m/x STREAM",
    "11:57:05  INFO    ▶ abcdef0123456 OPENAI m/x STREAM",
    "11:57:05\tINFO\t▶\tabc123\tOPENAI\tm/x\tSTREAM",
    "11:57:05  INFO    ▶ abc124 OPENAI m/x stream",
    "11:57:05  INFO    ▶ abc125 OPENAI m/x STREAMING",
]


def _write_log(tmp_path: Path, lines, name="proxy.log") -> Path:
    path = tmp_path / name
    if isinstance(lines, bytes):
        path.write_bytes(lines)
    else:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _tail_state(tail: ls.LogTail):
    return (
        list(tail._raw),
        [dict(r) for r in tail._records],
        list(tail._errors),
        tail.requests(limit=500),
        tail.raw_lines(limit=500),
        tail.recent_errors(limit=100),
        tail.summary(),
    )


def _backfill_both(tmp_path, monkeypatch, helper_binary, lines,
                   max_lines=4000, name="proxy.log"):
    """(python, rust) tail states; asserts Rust ran and parity."""
    path = _write_log(tmp_path, lines, name)
    expected_tail = ls.LogTail(path)
    expected_count = expected_tail.backfill(max_lines=max_lines)
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV, str(helper_binary))
    direct = ls._backfill_rust(path, max_lines, ls.LogTail.MAX_BACKFILL_BYTES)
    assert direct is not None, "helper declined/fell back unexpectedly"
    got_tail = ls.LogTail(path)
    got_count = got_tail.backfill(max_lines=max_lines)
    assert got_count == expected_count
    assert _tail_state(got_tail) == _tail_state(expected_tail)
    return expected_tail, got_tail


def test_logtail_flag_off_spawns_nothing(tmp_path, monkeypatch,
                                         frozen_wallclock):
    path = _write_log(tmp_path, CORPUS)

    def boom(*a, **k):
        raise AssertionError("process spawned while flag off")

    monkeypatch.setattr(ls.subprocess, "run", boom)
    tail = ls.LogTail(path)
    assert tail.backfill() == len(CORPUS)
    assert tail.summary()["total"] > 0


def test_logtail_small_backfill_spawns_nothing(tmp_path, monkeypatch,
                                               frozen_wallclock):
    path = _write_log(tmp_path, CORPUS)
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")

    def boom(*a, **k):
        raise AssertionError("process spawned for a small backfill")

    monkeypatch.setattr(ls.subprocess, "run", boom)
    tail = ls.LogTail(path)
    assert tail.backfill(max_lines=10) == 10


def test_logtail_corpus_parity(tmp_path, monkeypatch, helper_binary,
                               frozen_wallclock):
    monkeypatch.setattr(ls, "_RUST_LOG_TAIL_MIN_LINES", 0)
    _backfill_both(tmp_path, monkeypatch, helper_binary, CORPUS)


def test_logtail_window_slicing_parity(tmp_path, monkeypatch, helper_binary,
                                       frozen_wallclock):
    # More lines than max_lines, a trailing partial line, and a byte cap
    # small enough to start mid-line: window selection must match.
    lines = [
        f"11:57:{i % 60:02d}  INFO    req={i:06x} key_idx=1 status=200"
        for i in range(600)
    ]
    monkeypatch.setattr(ls.LogTail, "MAX_BACKFILL_BYTES", 8192)
    path = tmp_path / "proxy.log"
    path.write_text("\n".join(lines) + "\n11:58:00  INFO    partial",
                    encoding="utf-8")
    expected_tail = ls.LogTail(path)
    expected_count = expected_tail.backfill(max_lines=300)
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV, str(helper_binary))
    direct = ls._backfill_rust(path, 300, 8192)
    assert direct is not None
    got_tail = ls.LogTail(path)
    assert got_tail.backfill(max_lines=300) == expected_count
    assert _tail_state(got_tail) == _tail_state(expected_tail)
    # Handover: poll() picks up the completed partial line exactly once.
    with path.open("a", encoding="utf-8") as fh:
        fh.write(" line done\n")
    assert got_tail.poll() == 1
    assert expected_tail.poll() == 1
    assert _tail_state(got_tail) == _tail_state(expected_tail)


def test_logtail_generated_4000_parity(tmp_path, monkeypatch, helper_binary,
                                       frozen_wallclock):
    rng = random.Random(20261231)
    lines = []
    for i in range(4000):
        rid = f"{rng.randrange(0xFFFFFF):06x}"
        kind = i % 5
        if kind == 0:
            lines.append(
                f"11:{i % 60:02d}:{i % 60:02d}  INFO    ▶ {rid} OPENAI "
                f"vendor/model-{i % 37}:free provider=openrouter STREAM")
        elif kind == 1:
            lines.append(
                f"11:{i % 60:02d}:{(i + 1) % 60:02d}  INFO    req={rid} "
                f"key_idx={i % 31} status={rng.choice([200, 429, 500])}")
        elif kind == 2:
            lines.append(
                f"11:{i % 60:02d}:{(i + 2) % 60:02d}  SUCCESS ✓ {rid} 200 "
                f"OPENAI/vendor/model-{i % 37}:free")
        elif kind == 3:
            lines.append(
                f"11:{i % 60:02d}:{(i + 3) % 60:02d}  WARNING req={rid} "
                f"key_idx={i % 7} upstream rejected status=429 stream=1")
        else:
            lines.append(
                f"11:{i % 60:02d}:{(i + 4) % 60:02d}  ERROR   ✗ REQ {rid} "
                f"{rng.choice([400, 404, 500, 503])} failed attempt {i}")
    _backfill_both(tmp_path, monkeypatch, helper_binary, lines)


def test_logtail_crlf_and_no_final_newline(tmp_path, monkeypatch,
                                           helper_binary, frozen_wallclock):
    monkeypatch.setattr(ls, "_RUST_LOG_TAIL_MIN_LINES", 0)
    data = ("\r\n".join(CORPUS[:12]) + "\r\n"
            + "11:59:59  INFO    trailing partial").encode()
    path = _write_log(tmp_path, data)
    expected_tail = ls.LogTail(path)
    expected_count = expected_tail.backfill()
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV, str(helper_binary))
    assert ls._backfill_rust(path, 4000,
                             ls.LogTail.MAX_BACKFILL_BYTES) is not None
    got_tail = ls.LogTail(path)
    assert got_tail.backfill() == expected_count
    assert _tail_state(got_tail) == _tail_state(expected_tail)


@pytest.mark.parametrize("lines", [
    ["11:57:05  INFO    ▶ fb34f0 OPENAI modél/x STREAM"],  # non-ASCII alnum
    [b"11:57:05  INFO    \xff\xfe broken bytes"],
])
def test_logtail_declines_to_python(tmp_path, monkeypatch, helper_binary,
                                    frozen_wallclock, lines):
    monkeypatch.setattr(ls, "_RUST_LOG_TAIL_MIN_LINES", 0)
    if isinstance(lines[0], bytes):
        path = _write_log(tmp_path, lines[0] + b"\n")
    else:
        path = _write_log(tmp_path, lines)
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV, str(helper_binary))
    assert ls._backfill_rust(path, 4000,
                             ls.LogTail.MAX_BACKFILL_BYTES) is None
    # The helper itself must emit the fallback marker, not a guess.
    proc = subprocess.run(
        [str(helper_binary), "logtail"],
        input=json.dumps({"path": str(path), "max_lines": 4000,
                          "max_bytes": ls.LogTail.MAX_BACKFILL_BYTES}) + "\n",
        capture_output=True, text=True, timeout=30,
    )
    assert json.loads(proc.stdout) == {"__fallback__": True}
    # And the flagged backfill still equals the Python reference.
    expected_tail = ls.LogTail(path)
    expected_tail.backfill()
    got_tail = ls.LogTail(path)
    got_tail.backfill()
    assert _tail_state(got_tail) == _tail_state(expected_tail)


def _fake_helper(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-helper"
    script.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.mark.parametrize("body", [
    "print('not json')",
    "print('{\"__fallback__\": true}')",
    # Shape-valid but unredacted raw msg: must never be trusted.
    "import json; print(json.dumps({'entries': [{'raw': {'secs': 1, "
    "'level': 'INFO', 'msg': 'key sk-abcdefgh12345678', 'ck': 'x|'}, "
    "'parsed': None}], 'count': 1, 'handover': 0, 'size': 0}))",
    "import sys; sys.exit(3)",
])
def test_logtail_bad_helper_falls_back(tmp_path, monkeypatch,
                                       frozen_wallclock, body):
    monkeypatch.setattr(ls, "_RUST_LOG_TAIL_MIN_LINES", 0)
    path = _write_log(tmp_path, CORPUS)
    expected_tail = ls.LogTail(path)
    expected_tail.backfill()
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV,
                       str(_fake_helper(tmp_path, body)))
    got_tail = ls.LogTail(path)
    got_tail.backfill()
    assert _tail_state(got_tail) == _tail_state(expected_tail)


def test_logtail_missing_binary_falls_back(tmp_path, monkeypatch,
                                           frozen_wallclock):
    monkeypatch.setattr(ls, "_RUST_LOG_TAIL_MIN_LINES", 0)
    path = _write_log(tmp_path, CORPUS)
    expected_tail = ls.LogTail(path)
    expected_tail.backfill()
    monkeypatch.setenv(ls.RUST_LOG_TAIL_FLAG_ENV, "1")
    monkeypatch.setenv(ls.RUST_LOG_TAIL_BIN_ENV, "/nonexistent/helper")
    got_tail = ls.LogTail(path)
    got_tail.backfill()
    assert _tail_state(got_tail) == _tail_state(expected_tail)


# ---------------------------------------------------------------------------
# Vault search
# ---------------------------------------------------------------------------

def _python_ranked(query, rows, limit):
    q = vault._tokens(query)
    scored = []
    for row in rows:
        overlap = len(q & vault._tokens(
            row["chunk"] + " " + row["heading"] + " " + row["path"]))
        if q and overlap == 0:
            continue
        boost = 3.0 if q & vault._tokens(row["path"]) else 0.0
        scored.append((overlap + boost, row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _s, row in scored[:limit]]


VAULT_ROWS = [
    {"path": "notes/atlas.md", "heading": "Rust proxy",
     "chunk": "Atlas proxy routing for coding agents, rust sidecars"},
    {"path": "notes/other.md", "heading": "Other",
     "chunk": "atlas only, nothing else relevant here"},
    {"path": "notes/none.md", "heading": "None",
     "chunk": "completely unrelated content about gardening"},
    {"path": "rust/notes.md", "heading": "Rust",
     "chunk": "rust rust rust, proxy proxy"},
    {"path": "notes/café.md", "heading": "Café",
     "chunk": "café atlas — naïve résumé, emoji 🚀 proxy"},
    {"path": "notes/tie-a.md", "heading": "Tie", "chunk": "atlas proxy"},
    {"path": "notes/tie-b.md", "heading": "Tie", "chunk": "proxy atlas"},
    {"path": "notes/short.md", "heading": "ab", "chunk": "ab cd ef atlas"},
]


@pytest.mark.parametrize("query", [
    "atlas rust", "proxy", "atlas proxy rust", "", "ab",
    "gardening atlas", "ATLAS Rust", "nonexistenttoken",
])
def test_vault_ranking_parity(monkeypatch, helper_binary, query):
    monkeypatch.setattr(vault, "_RUST_VAULT_MIN_CHARS", 0)
    monkeypatch.setenv(vault.RUST_VAULT_FLAG_ENV, "1")
    monkeypatch.setenv(vault.RUST_VAULT_BIN_ENV, str(helper_binary))
    got = vault._search_rows_rust(query, VAULT_ROWS, 8, vault._tokens(query))
    assert got is not None, "helper declined/fell back unexpectedly"
    assert got == _python_ranked(query, VAULT_ROWS, 8)


def test_vault_flag_off_and_small_spawn_nothing(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("process spawned")

    monkeypatch.setattr(vault.subprocess, "run", boom)
    # Flag off.
    assert vault._search_rows_rust(
        "atlas", VAULT_ROWS, 8, vault._tokens("atlas")) is None
    # Flag on but below the size gate.
    monkeypatch.setenv(vault.RUST_VAULT_FLAG_ENV, "1")
    assert vault._search_rows_rust(
        "atlas", VAULT_ROWS, 8, vault._tokens("atlas")) is None


def test_vault_declines_exotic_lowercase(monkeypatch, helper_binary):
    monkeypatch.setattr(vault, "_RUST_VAULT_MIN_CHARS", 0)
    monkeypatch.setenv(vault.RUST_VAULT_FLAG_ENV, "1")
    monkeypatch.setenv(vault.RUST_VAULT_BIN_ENV, str(helper_binary))
    rows = [{"path": "n.md", "heading": "x", "chunk": "İstanbul atlas"}]
    assert vault._search_rows_rust(
        "atlas", rows, 8, vault._tokens("atlas")) is None


def test_vault_bad_helper_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "_RUST_VAULT_MIN_CHARS", 0)
    monkeypatch.setenv(vault.RUST_VAULT_FLAG_ENV, "1")
    monkeypatch.setenv(vault.RUST_VAULT_BIN_ENV, str(_fake_helper(
        tmp_path,
        "import json; print(json.dumps({'hits': [[99, 1]]}))")))
    assert vault._search_rows_rust(
        "atlas", VAULT_ROWS, 8, vault._tokens("atlas")) is None
    monkeypatch.setenv(vault.RUST_VAULT_BIN_ENV, "/nonexistent/helper")
    assert vault._search_rows_rust(
        "atlas", VAULT_ROWS, 8, vault._tokens("atlas")) is None


def test_vault_search_integration_parity(_db_env, tmp_path, monkeypatch,
                                         helper_binary):
    """End-to-end vault.search over a >64K-char indexed vault."""
    from dashboard.api.services.atlas import store as atlas_store
    from dashboard.api.services.chat import store as chat_store
    chat_store.init_chat_tables()
    atlas_store.ensure()
    filler = ("atlas proxy rust dashboard session memory search token "
              * 40 + "\n")
    (tmp_path / "Atlas.md").write_text(
        "# Atlas\n\n" + filler * 30, encoding="utf-8")
    (tmp_path / "Garden.md").write_text(
        "# Garden\n\n" + ("gardening soil watering plants " * 2000),
        encoding="utf-8")
    (tmp_path / "Rust.md").write_text(
        "# Rust\n\n" + ("rust sidecar proxy " * 2000), encoding="utf-8")
    atlas_store.set_settings({"atlas_vault_path": str(tmp_path)})
    expected = vault.search("atlas rust proxy", limit=8)
    assert expected["configured"] and expected["results"]
    monkeypatch.setenv(vault.RUST_VAULT_FLAG_ENV, "1")
    monkeypatch.setenv(vault.RUST_VAULT_BIN_ENV, str(helper_binary))
    got = vault.search("atlas rust proxy", limit=8)
    assert got == expected
    # Prove the Rust path really ran at this size (not a silent fallback):
    # replay the exact rows search() scores through the client directly.
    from dashboard.api import db
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT path, heading, chunk FROM atlas_vault_chunk LIMIT 20000")]
    assert sum(len(r["chunk"]) for r in rows) >= vault._RUST_VAULT_MIN_CHARS
    direct = vault._search_rows_rust(
        "atlas rust proxy", rows, 8, vault._tokens("atlas rust proxy"))
    assert direct is not None
    assert [r["path"] for r in direct] == [
        r["path"] for r in expected["results"]]
