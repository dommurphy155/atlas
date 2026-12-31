"""Feature-flagged client for the Rust CLI helper, Python fallback.

Phase 3 of the selective Rust plan (``rust/README.md``): session JSONL
meta scanning (title/cwd/id/last-activity for Claude/Codex/Pi listings)
is the CLI/TUI hot loop — every listing re-parses the head+tail of up to
~220 transcript files. ``rust/crates/atlas-cli-helper`` reproduces the
Python meta scan in ``claude.py`` / ``codex.py`` / ``pi.py`` exactly for
a whole batch in one spawn.

Contract (same shape as the voice sidecar client):

* ``ATLAS_RUST_CLI_HELPER=1`` enables the Rust path; anything else
  (including unset) is pure Python, exactly as today, and no process is
  spawned and no binary is even stat'ed.
* ``ATLAS_RUST_CLI_HELPER_BIN`` overrides the binary location (default
  ``<repo>/rust/bin/atlas-cli-helper``, built by
  ``scripts/build_rust_sidecars.sh`` when cargo is present).
* Any failure — flag off, binary missing/not executable, timeout,
  non-zero exit, malformed or shape-mismatched output, or the helper's
  own ``{"__fallback__": true}`` marker for input it cannot reproduce
  bit-for-bit — returns ``None`` and the caller redoes the whole batch
  with the Python reference implementation. Output is therefore
  identical either way; rollback is flag off.
* The env is read on every call so tests/operators can flip the flag
  without reimporting.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

FLAG_ENV = "ATLAS_RUST_CLI_HELPER"
BIN_ENV = "ATLAS_RUST_CLI_HELPER_BIN"
TIMEOUT_S = 15.0

# Exact meta shapes the Python providers return; anything else is a
# fallback, never a guess.
_META_SHAPES = {
    "claude": {"title": str, "cwd": str, "ts": int},
    "codex": {"id": str, "cwd": str, "title": str, "ts": int},
    "pi": {"id": str, "cwd": str, "title": str, "ts": int},
}


def enabled() -> bool:
    return os.environ.get(FLAG_ENV, "0") == "1"


def _binary() -> Path:
    override = os.environ.get(BIN_ENV, "")
    if override:
        return Path(override)
    repo = Path(__file__).resolve().parents[5]
    name = "atlas-cli-helper.exe" if os.name == "nt" else "atlas-cli-helper"
    return repo / "rust" / "bin" / name


def _run(args: list[str], payload: str) -> list[Any] | None:
    """Run the helper; parsed stdout JSON lines, or None to fall back."""
    try:
        proc = subprocess.run(
            [str(_binary()), *args],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None
    if proc.returncode != 0:
        return None
    rows: list[Any] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            return None
    return rows


def _valid_meta(agent: str, row: Any) -> bool:
    if row is None:
        return True  # unreadable/dropped, exactly as Python returns
    shape = _META_SHAPES[agent]
    if not isinstance(row, dict) or set(row) != set(shape):
        return False
    return all(
        isinstance(row[key], kind) and not isinstance(row[key], bool)
        for key, kind in shape.items()
    )


def meta_batch(
    agent: str, items: list[tuple[Path, str]]
) -> list[dict[str, Any] | None] | None:
    """Meta dicts (or None per dropped file) for ``items``, in order.

    ``items`` is ``[(path, slug)]`` (slug only used for claude). Returns
    ``None`` for the whole batch when the Rust path is off or anything
    about it is untrustworthy; the caller then runs the Python scan.
    """
    if not enabled() or agent not in _META_SHAPES or not items:
        return None
    payload = "".join(
        json.dumps({"path": str(path), "slug": slug}) + "\n"
        for path, slug in items
    )
    rows = _run(["meta", agent], payload)
    if rows is None or len(rows) != len(items):
        return None
    metas: list[dict[str, Any] | None] = []
    for (path, _slug), row in zip(items, rows):
        # The helper echoes each path; a row that does not line up with
        # the request (broken/reordering helper) is a fallback, and a
        # bare null can never masquerade as "unreadable file".
        if not isinstance(row, dict) or set(row) != {"path", "meta"}:
            return None
        if row["path"] != str(path) or not _valid_meta(agent, row["meta"]):
            return None
        metas.append(row["meta"])
    return metas


def codex_index(path: Path) -> dict[str, str] | None:
    """``{session_id: title}`` from the Codex session index, or None."""
    if not enabled():
        return None
    rows = _run(["codex-index"], json.dumps({"path": str(path)}) + "\n")
    if rows is None or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    index = rows[0]
    if set(index) == {"__fallback__"}:
        return None
    if not all(
        isinstance(k, str) and isinstance(v, str) for k, v in index.items()
    ):
        return None
    return index
