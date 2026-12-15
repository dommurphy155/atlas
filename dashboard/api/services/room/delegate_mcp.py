"""``atlas_delegate`` MCP stdio server — Hermes' delegation tool (§2.6).

Hermes 0.19.0 ACP accepts ``mcpServers`` on ``session/new`` /
``session/resume`` (verified in the installed ``acp_adapter/server.py``
``_register_session_mcp_servers``): each stdio server is registered and
its tools join the session tool surface under toolset ``mcp-<name>``,
wire name ``mcp__<server>__<tool>``. The room adapter therefore passes
one server, ``atlas-room``, running this module:

    python -m dashboard.api.services.room.delegate_mcp

with configuration in the environment (set by the adapter, never by
the model):

* ``ATLAS_ROOM_ID``            room the delegations belong to
* ``ATLAS_ROOM_CWD``           room folder scope is validated against
* ``ATLAS_ROOM_DELEGATE_QUEUE``  JSONL queue file the dispatcher consumes
* ``ATLAS_ROOM_STEPS_USED`` / ``ATLAS_ROOM_CYCLES_USED`` /
  ``ATLAS_ROOM_DELEGATIONS_THIS_ACTIVATION``  chain snapshot at spawn
  (the dispatcher re-validates against live counters on consume; this
  snapshot only gives Hermes immediate, honest feedback)

Behaviour: ``tools/call atlas_delegate`` validates the typed arguments
with :mod:`.delegation`. Invalid -> tool result with ``isError: true``
carrying the schema errors (Hermes may correct and retry; nothing is
queued). Valid -> the normalised envelope is appended to the queue
file (flock-protected JSONL) and the tool result confirms the task id
plus any budget clamps. Prose is never parsed.

The server is deliberately dependency-free (newline-delimited JSON-RPC
2.0, MCP ``initialize`` / ``tools/list`` / ``tools/call`` / ``ping``)
so it runs under whatever Python the dashboard runs.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .delegation import (ATLAS_DELEGATE_TOOL, ChainBudget,
                         validate_envelope)

SERVER_NAME = "atlas-room"
PROTOCOL_VERSION = "2024-11-05"


def _chain_from_env() -> ChainBudget:
    def _int(name: str) -> int:
        try:
            return max(0, int(os.environ.get(name) or 0))
        except ValueError:
            return 0

    return ChainBudget(
        steps_used=_int("ATLAS_ROOM_STEPS_USED"),
        review_cycles_used=_int("ATLAS_ROOM_CYCLES_USED"),
        delegations_this_activation=_int(
            "ATLAS_ROOM_DELEGATIONS_THIS_ACTIVATION"))


def queue_path() -> Path:
    raw = os.environ.get("ATLAS_ROOM_DELEGATE_QUEUE", "").strip()
    if raw:
        return Path(raw)
    base = os.environ.get("DASHBOARD_DATA_DIR", "").strip() or "/tmp"
    return Path(base) / "room-delegate-queue.jsonl"


def append_delegation(record: dict[str, Any],
                      path: Path | None = None) -> None:
    """Append one validated delegation to the dispatcher queue."""
    path = path or queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_queue(path: Path | None = None) -> list[dict[str, Any]]:
    """All queued delegation records (dispatcher consumes + truncates
    under its own lock; malformed lines are skipped, never dispatched)."""
    path = path or queue_path()
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8",
                               errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(
                record.get("envelope"), dict):
            records.append(record)
    return records


def handle_delegate(arguments: Any) -> dict[str, Any]:
    """Validate one atlas_delegate call; queue it if valid.

    Returns an MCP tool result. This is the exact function the stdio
    loop calls, so tests exercise the real path without a process.
    """
    room_cwd = os.environ.get("ATLAS_ROOM_CWD", "").strip()
    result = validate_envelope(arguments, room_cwd=room_cwd,
                               chain=_chain_from_env(),
                               delegator="hermes")
    if not result.ok:
        return {"content": [{"type": "text",
                             "text": result.tool_result_text()}],
                "isError": True}
    record = {
        "kind": "delegation",
        "room_id": os.environ.get("ATLAS_ROOM_ID", ""),
        "queued_at": time.time(),
        "envelope": result.envelope,
        "warnings": result.warnings,
        "clamped": result.clamped,
    }
    try:
        append_delegation(record)
    except OSError as exc:
        # Queue unavailable = delegation unavailable (§2.6 fail-safe).
        # Report honestly; the dispatcher raises the unavailable card.
        return {"content": [{"type": "text", "text":
                             "Delegation could not be queued "
                             f"({exc}). Nothing was dispatched. Tell "
                             "Dominic delegation is unavailable and "
                             "post your plan as prose."}],
                "isError": True}
    return {"content": [{"type": "text",
                         "text": result.tool_result_text()}],
            "isError": False}


def handle_request(obj: Any) -> dict[str, Any] | None:
    """One JSON-RPC message -> response dict, or None for notifications."""
    if not isinstance(obj, dict):
        return None
    method = obj.get("method")
    rpc_id = obj.get("id")
    if method is None:
        return None
    if rpc_id is None:
        return None  # notification (initialized, cancelled, ...)
    params = obj.get("params") if isinstance(obj.get("params"), dict) \
        else {}

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({
            "protocolVersion": params.get("protocolVersion")
            or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": "1"},
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [ATLAS_DELEGATE_TOOL]})
    if method == "tools/call":
        name = params.get("name")
        if name != ATLAS_DELEGATE_TOOL["name"]:
            return ok({"content": [{"type": "text", "text":
                                    f"unknown tool {name!r}; only "
                                    f"atlas_delegate exists"}],
                       "isError": True})
        return ok(handle_delegate(params.get("arguments")))
    return err(-32601, f"method not found: {method}")


def mcp_server_entry(*, room_id: str, room_cwd: str, queue: str,
                     chain: ChainBudget | None = None,
                     python: str | None = None,
                     repo_root: str | None = None) -> dict[str, Any]:
    """ACP ``mcpServers`` entry for this server (adapter-side).

    Shape per ACP McpServerStdio: {name, command, args, env:[{name,
    value}]}. The server name is fixed (``atlas-room``) so the wire
    tool name is stable for the role prompt:
    ``mcp__atlas_room__atlas_delegate``. One Hermes process serves one
    room session in the room adapter, so a fixed name cannot cross
    rooms; the queue path + room id in env bind it regardless.
    """
    chain = chain or ChainBudget()
    env = {
        "ATLAS_ROOM_ID": room_id,
        "ATLAS_ROOM_CWD": room_cwd,
        "ATLAS_ROOM_DELEGATE_QUEUE": queue,
        "ATLAS_ROOM_STEPS_USED": str(chain.steps_used),
        "ATLAS_ROOM_CYCLES_USED": str(chain.review_cycles_used),
        "ATLAS_ROOM_DELEGATIONS_THIS_ACTIVATION": str(
            chain.delegations_this_activation),
    }
    if repo_root:
        env["PYTHONPATH"] = repo_root
    return {
        "name": SERVER_NAME,
        "command": python or sys.executable,
        "args": ["-m", "dashboard.api.services.room.delegate_mcp"],
        "env": [{"name": k, "value": v} for k, v in env.items()],
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        response = handle_request(obj)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
