"""Compatibility tests for the Rust tokens log scan (phase 4).

Contract under test (rust/README.md): ATLAS_RUST_TOKENS off = pure
Python and no process is spawned; on + healthy helper = identical
UsageData/summary/render to the Python regex scan; on + missing/
garbage/fallback helper = automatic Python fallback, still identical.
The real-binary tests build the stdlib-only crate when cargo is
available and skip otherwise (an Atlas install without cargo is fully
supported). Where parity is asserted, the tests also assert the Rust
path actually ran (direct client call is not None) so a silent
fallback cannot masquerade as parity — except the decline cases,
where the helper must return its {"__fallback__": true} marker.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import tokens_cli as tc  # noqa: E402

NOW = datetime(2026, 12, 9, 12, 0, 0)
START = "11:48:37  INFO    ▶ 402e39 ANTHROPIC nvidia/nemotron-3-ultra-550b-a55b:free STREAM"
DONE = (
    "11:49:01  SUCCESS ✓ 402e39  200  2.10s  │ IN 1,000 │ OUT 500 "
    "│ TOTAL 1,500 │ 700 tok/s  │ cached 900"
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv(tc.RUST_TOKENS_FLAG_ENV, raising=False)
    monkeypatch.delenv(tc.RUST_TOKENS_BIN_ENV, raising=False)
    monkeypatch.delenv("ATLAS_PROXY_LOG", raising=False)


def _repo(tmp_path: Path, files: dict[str, str | bytes]) -> Path:
    logdir = tmp_path / "proxy" / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    for suffix, text in files.items():
        path = logdir / f"atlas-proxy.log{suffix}"
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
    return tmp_path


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
            cargo, "build", "--release", "--offline",
            "--manifest-path", str(REPO / "rust/Cargo.toml"),
            "-p", "atlas-cli-helper",
        ],
        capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    binary = REPO / "rust/target/release/atlas-cli-helper"
    assert binary.is_file()
    return binary


def _collect_both(tmp_path, monkeypatch, helper_binary, files, now=NOW):
    """(python, rust) UsageData; asserts Rust really ran and parity."""
    repo = _repo(tmp_path, files)
    expected = tc.collect_usage(repo, now=now)
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(tc.RUST_TOKENS_BIN_ENV, str(helper_binary))
    direct = tc._collect_usage_rust(repo, tc.log_files(repo), now)
    assert direct is not None, "helper declined/fell back unexpectedly"
    got = tc.collect_usage(repo, now=now)
    assert got == expected
    assert tc.summarize(got, "openrouter", now=now) == tc.summarize(
        expected, "openrouter", now=now
    )
    render = lambda d: tc.render(  # noqa: E731
        tc.summarize(d, "openrouter", now=now), d, "openrouter", width=100
    ).renderable.plain
    assert render(got) == render(expected)
    return expected, got


# ---------------------------------------------------------------------------
# Flag / fallback contract (no real binary needed)
# ---------------------------------------------------------------------------

def test_flag_off_spawns_nothing(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"": START + "\n" + DONE + "\n"})

    def boom(*a, **k):
        raise AssertionError("process spawned while flag off")

    monkeypatch.setattr(tc.subprocess, "run", boom)
    assert tc._rust_tokens_enabled() is False
    data = tc.collect_usage(repo, now=NOW)
    assert data.token_records == 1


def test_flag_on_no_files_spawns_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")

    def boom(*a, **k):
        raise AssertionError("process spawned with no log files")

    monkeypatch.setattr(tc.subprocess, "run", boom)
    assert tc.collect_usage(tmp_path, now=NOW).files_scanned == 0


def test_flag_on_aware_now_stays_python(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"": START + "\n" + DONE + "\n"})
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")

    def boom(*a, **k):
        raise AssertionError("process spawned for aware now")

    monkeypatch.setattr(tc.subprocess, "run", boom)
    data = tc.collect_usage(repo, now=NOW.replace(tzinfo=timezone.utc))
    assert data.token_records == 1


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
        "print('{\"nope\": 1}')",
        # Helper's own cannot-guarantee-parity marker.
        "print('{\"__fallback__\": true}')",
        # Two output lines.
        "print('{}'); print('{}')",
        # Right shape, wrong files_scanned.
        "import json; print(json.dumps({'records': [], 'requests_seen': 0,"
        " 'token_records': 0, 'files_scanned': 99}))",
        # Unsanitised model field (broken/hostile helper).
        "import json; print(json.dumps({'records': [{'rid': 'abc123',"
        " 'secs': 0, 'protocol': 'OPENAI', 'model': 'evil\\x1b[31m',"
        " 'status': None, 'input_tokens': None, 'output_tokens': None,"
        " 'total_tokens': None, 'cached_tokens': None}],"
        " 'requests_seen': 1, 'token_records': 0, 'files_scanned': 1}))",
        # Duplicate rid (dict semantics violated).
        "import json; r = {'rid': 'abc123', 'secs': 0, 'protocol': '',"
        " 'model': '', 'status': None, 'input_tokens': None,"
        " 'output_tokens': None, 'total_tokens': None,"
        " 'cached_tokens': None}; print(json.dumps({'records': [r, r],"
        " 'requests_seen': 2, 'token_records': 0, 'files_scanned': 1}))",
        # Bool is not a count.
        "import json; print(json.dumps({'records': [],"
        " 'requests_seen': True, 'token_records': 0, 'files_scanned': 1}))",
    ],
)
def test_bad_helper_falls_back_to_python(tmp_path, monkeypatch, body):
    repo = _repo(tmp_path, {"": START + "\n" + DONE + "\n"})
    expected = tc.collect_usage(repo, now=NOW)
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(tc.RUST_TOKENS_BIN_ENV, str(_fake_binary(tmp_path, body)))
    assert tc.collect_usage(repo, now=NOW) == expected


def test_missing_binary_falls_back_to_python(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"": START + "\n" + DONE + "\n"})
    expected = tc.collect_usage(repo, now=NOW)
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(tc.RUST_TOKENS_BIN_ENV, str(tmp_path / "no-such-helper"))
    assert tc.collect_usage(repo, now=NOW) == expected


def test_slow_helper_times_out_to_python(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"": START + "\n" + DONE + "\n"})
    expected = tc.collect_usage(repo, now=NOW)
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(
        tc.RUST_TOKENS_BIN_ENV,
        str(_fake_binary(tmp_path, "import time; time.sleep(5)")),
    )
    monkeypatch.setattr(tc, "_RUST_TOKENS_TIMEOUT_S", 0.2)
    assert tc.collect_usage(repo, now=NOW) == expected


def test_build_script_copies_binaries():
    build = (REPO / "scripts/build_rust_sidecars.sh").read_text()
    assert 'cp "$REPO_ROOT/rust/target/release/$bin"' in build
    assert '"$REPO_ROOT/rust/bin/$bin"' in build


# ---------------------------------------------------------------------------
# Real binary parity
# ---------------------------------------------------------------------------

EDGE_LINES = [
    START,
    DONE,
    # cached absent / tok/s absent / cached without tok/s
    "00:13:20  SUCCESS ✓ 024ce7  200  3.24s  │ IN 109,320 │ OUT 100 │ TOTAL 109,420 │ 473 tok/s",
    "00:14:20  SUCCESS ✓ 024ce8  200  3.24s  │ IN 10 │ OUT 5 │ TOTAL 15",
    "00:15:20  WARNING ✗ 024ce9  429  0.24s  │ IN 10 │ OUT 0 │ TOTAL 10 │ cached 3",
    # status absent: two spaces match, one space cannot (DONE fills 8)
    "00:16:20  INFO    ▶ aaaa01 OPENAI m/one STREAM",
    "00:16:21  SUCCESS ✓ aaaa01  8.08s  │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:16:22  INFO    ▶ aaaa02 OPENAI m/two STREAM",
    "00:16:23  SUCCESS ✓ aaaa02 8.08s  │ IN 1 │ OUT 2 │ TOTAL 3",
    # duration shapes, comma-mangled numbers, leading zeros
    "00:17:20  ERROR   ✗ bbbb01 500 .5s │ IN 1,,2, │ OUT 007 │ TOTAL 19 │ ,389 tok/s │ cached 4abc",
    "00:17:21  SUCCESS ✓ bbbb02 200 8..s │ IN 1 │ OUT 2 │ TOTAL 3x",
    "00:17:22  SUCCESS ✓ bbbb03 200 8s │ IN 1 │ OUT 2 │ TOTAL 3 │ 9 tok/sx │ cached 4",
    # unanchored search: junk prefix, nested timestamp
    "junk junk 00:18:20 SUCCESS ✓ cccc01 200 8s │ IN 4 │ OUT 5 │ TOTAL 9 │ cached 1",
    "00:18:21 INFO ▶ cccc02 OPENAI 00:18:22 SUCCESS ✓ cccc03 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    # rid length bounds (3 and 13 never match; 4 and 12 do)
    "00:19:20 SUCCESS ✓ abc 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:19:21 SUCCESS ✓ abcdef0123456 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:19:22 SUCCESS ✓ ab12 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:19:23 SUCCESS ✓ abcdef012345 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    # DONE shapes: REQ form, no trailing ws, trailing ws, status junk
    "00:20:20 INFO ▶ dddd01 OPENAI m/done STREAM",
    "00:20:21 SUCCESS ✓ REQ dddd01 201",
    "00:20:22 INFO ▶ dddd02 OPENAI m/done2 STREAM",
    "00:20:23 SUCCESS ✓ dddd02",
    "00:20:24 SUCCESS ✓ dddd02 ",
    "00:20:25 INFO ▶ dddd03 OPENAI m/done3 STREAM",
    "00:20:26 SUCCESS ✓ dddd03 202abc",
    # DONE must not overwrite a token status
    "00:21:20 SUCCESS ✓ eeee01 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:21:21 SUCCESS ✓ eeee01 500",
    # duplicate token line overwrites counts/time; duplicate start
    # overwrites protocol/model but not the token time
    "00:22:20 INFO ▶ ffff01 OPENAI m/first STREAM",
    "00:22:21 SUCCESS ✓ ffff01 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "00:22:22 SUCCESS ✓ ffff01 201 9s │ IN 10 │ OUT 20 │ TOTAL 30 │ cached 5",
    "00:22:23 INFO ▶ ffff01 ANTHROPIC m/second STREAM",
    # token before start; start-only; unknown DONE ignored
    "00:23:20 SUCCESS ✓ 1111aa 200 8s │ IN 7 │ OUT 8 │ TOTAL 15",
    "00:23:21 INFO ▶ 1111aa OPENAI m/late STREAM",
    "00:23:22 INFO ▶ 2222bb OPENAI m/only STREAM",
    "00:23:23 SUCCESS ✓ 3333cc 404",
    # out-of-clock-range timestamp still matches both parsers
    "99:99:99 INFO ▶ 4444dd OPENAI m/clock STREAM",
    # huge counts stay exact (beyond i64)
    "00:24:20 SUCCESS ✓ 5555ee 200 8s │ IN 123456789012345678901234567890 "
    "│ OUT 1 │ TOTAL 123456789012345678901234567891",
    # unicode / emoji model, exotic digit inside model (no decline)
    "00:25:20 INFO ▶ 6666ff OPENAI modél-߃²/😀 STREAM",
    "00:25:21 SUCCESS ✓ 6666ff 200 8s │ IN 1 │ OUT 2 │ TOTAL 3",
    "",
    "not a log line at all ߃²",
]


def test_real_helper_edge_lines(tmp_path, monkeypatch, helper_binary):
    text = "\n".join(EDGE_LINES) + "\n"
    _collect_both(tmp_path, monkeypatch, helper_binary, {"": text})


def test_real_helper_rotations_join(tmp_path, monkeypatch, helper_binary):
    files = {
        ".3": START + "\n",
        ".2": "garbage\n" + DONE + "\n",
        ".1": "00:30:00 INFO ▶ 7777aa OPENAI m/rot STREAM\n",
        "": "00:30:10 SUCCESS ✓ 7777aa 200 1s │ IN 5 │ OUT 5 │ TOTAL 10\n",
    }
    expected, _ = _collect_both(tmp_path, monkeypatch, helper_binary, files)
    assert expected.files_scanned == 4


def test_real_helper_hostile_sanitize(tmp_path, monkeypatch, helper_binary):
    hostile = [
        ("OPENAI\x1b[?25l\x1b]8;;http://evil\x07", "evil\x1b[31mRED\x1b]0;pwned\x07‮m\x85odel"),
        ("P\x1b[31", "m\x1b]0;unterminated"),
        ("P\x1b\x1b[31mX", "m\x1b]0;t\x1b\\rest"),
        ("P\u200b\u202e\ufeffX", "m\u2060\u2064odel"),
        ("OPENAI", "x" * 200),
        ("OPENAI", "é" * 200),
    ]
    lines = []
    for i, (proto, model) in enumerate(hostile):
        rid = f"a{i:05d}"
        lines.append(f"10:0{i}:00 INFO ▶ {rid} {proto} {model} STREAM")
        lines.append(
            f"10:0{i}:30 SUCCESS ✓ {rid} 200 1s │ IN 1 │ OUT 1 │ TOTAL 2"
        )
    _collect_both(
        tmp_path, monkeypatch, helper_binary, {"": "\n".join(lines) + "\n"}
    )


def test_real_helper_newline_shapes(tmp_path, monkeypatch, helper_binary):
    # CRLF, bare CR, and no final newline (DONE trailing-ws semantics).
    blob = (
        (START + "\r\n" + DONE + "\r").encode()
        + b"10:00:00 INFO \xe2\x96\xb6 abc123 OPENAI m/cr STREAM\r"
        + b"10:00:10 SUCCESS \xe2\x9c\x93 abc123 200"
    )
    _collect_both(tmp_path, monkeypatch, helper_binary, {"": blob})


def test_real_helper_bom_and_empty(tmp_path, monkeypatch, helper_binary):
    _collect_both(tmp_path / "a", monkeypatch, helper_binary, {"": ""})
    _collect_both(
        tmp_path / "b", monkeypatch, helper_binary,
        {"": "\ufeff" + START + "\n" + DONE + "\n"},
    )


def _direct_helper(helper_binary: Path, path: Path) -> dict:
    proc = subprocess.run(
        [str(helper_binary), "tokens"],
        input=json.dumps({"path": str(path)}) + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_helper_declines_invalid_utf8(tmp_path, monkeypatch, helper_binary):
    blob = (START + "\n").encode() + b"10:00:00 INFO \xff\xfe junk\n" + (
        DONE + "\n"
    ).encode()
    repo = _repo(tmp_path, {"": blob})
    log = repo / "proxy" / "logs" / "atlas-proxy.log"
    assert _direct_helper(helper_binary, log) == {"__fallback__": True}
    expected = tc.collect_usage(repo, now=NOW)
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(tc.RUST_TOKENS_BIN_ENV, str(helper_binary))
    assert tc.collect_usage(repo, now=NOW) == expected


def test_helper_declines_exotic_digit_status(tmp_path, monkeypatch, helper_binary):
    # Arabic-Indic status: Python \d/int() accept it; the helper must
    # decline rather than guess, and the fallback stays identical.
    line = "10:00:00 SUCCESS ✓ abc123 ٢٠٠ 8s │ IN 1 │ OUT 2 │ TOTAL 3\n"
    repo = _repo(tmp_path, {"": line})
    log = repo / "proxy" / "logs" / "atlas-proxy.log"
    assert _direct_helper(helper_binary, log) == {"__fallback__": True}
    expected = tc.collect_usage(repo, now=NOW)
    assert expected.records[0].status == 200
    monkeypatch.setenv(tc.RUST_TOKENS_FLAG_ENV, "1")
    monkeypatch.setenv(tc.RUST_TOKENS_BIN_ENV, str(helper_binary))
    assert tc.collect_usage(repo, now=NOW) == expected


def test_real_helper_fuzz(tmp_path, monkeypatch, helper_binary):
    rng = random.Random(20261231)
    seps = [" ", "  ", "\t", "\xa0", "\u2003", "\x0b", "\x1c"]
    levels = ["INFO", "SUCCESS", "WARNING", "ERROR", "DEBUG", "INF0"]
    rids = ["abc123", "402e39", "ab12", "abcdef012345", "abc", "ABC123", "zzzz"]
    models = ["m/one", "nvidia/x:free", "modél/😀", "evil\x1b[31mRED", "a" * 40]

    def ts():
        return f"{rng.randrange(0, 30):02d}:{rng.randrange(0, 70):02d}:{rng.randrange(0, 70):02d}"

    lines = []
    for _ in range(600):
        sep = lambda: rng.choice(seps)  # noqa: E731
        kind = rng.randrange(5)
        if kind == 0:
            lines.append(
                f"{ts()}{sep()}{rng.choice(levels)}{sep()}▶{sep()}"
                f"{rng.choice(rids)}{sep()}{rng.choice(['OPENAI', 'ANTHROPIC'])}"
                f"{sep()}{rng.choice(models)}{sep()}STREAM"
            )
        elif kind == 1:
            status = rng.choice(["200", "429", "", "  "])
            cached = rng.choice(["", " │ cached 9", " │ 12 tok/s │ cached 9",
                                   " │ 12 tok/s", " │ cached 9x"])
            lines.append(
                f"{ts()}{sep()}{rng.choice(levels[:4])}{sep()}"
                f"{rng.choice(['✓', '✗'])}{sep()}{rng.choice(rids)}{sep()}"
                f"{status}{sep()}{rng.choice(['8s', '8.08s', '.5s', '8'])}"
                f" │ IN {rng.choice(['1', '1,000', '1,,2'])} │ OUT 5"
                f" │ TOTAL 15{cached}"
            )
        elif kind == 2:
            lines.append(
                f"{ts()} {rng.choice(levels)} {rng.choice(['✓', '✗'])} "
                f"{rng.choice(['REQ ', ''])}{rng.choice(rids)}"
                f"{rng.choice([' 200', ' ', '', ' 404abc'])}"
            )
        elif kind == 3:
            lines.append(rng.choice(
                ["garbage", "", "12:34:56", "▶ ▶ ▶", "x" * 100,
                 f"junk {ts()} SUCCESS ✓ abc123 200 8s │ IN 1 │ OUT 2 │ TOTAL 3"]
            ))
        else:
            lines.append(
                f"{ts()} INFO ▶ {rng.choice(rids)} "
                f"{rng.choice(['OPENAI', 'P\x1b[31mX'])} {rng.choice(models)}"
            )
    text = "\n".join(lines) + "\n"
    _collect_both(tmp_path, monkeypatch, helper_binary, {"": text})
