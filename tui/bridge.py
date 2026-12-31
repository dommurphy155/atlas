"""JSON-lines bridge between the Rust TUI and the Python service layer.

The Rust binary (rust/crates/atlas-tui) owns the terminal: rendering,
arrows/Enter/tap input, native harness suspend+launch. Data stays
Python, reusing the exact backends the Textual TUI uses —
``LocalBackend`` in-process locally (same SQLite chat/room state, no
dashboard service/account/password) or ``AtlasClient`` HTTP when
``ATLAS_TUI_URL`` points remote — so Multi-Chat semantics, owner
stamping, mention routing and the sanitised harness launch env cannot
drift between the two TUIs. Python remains the reference and the
automatic fallback (missing binary / exit 42 -> Textual TUI).

Protocol (stdin/stdout, one JSON object per line):
    in : {"id": N, "method": "...", "args": {...}}
    out: {"id": N, "result": {...}} | {"id": N, "error": "..."}

Methods are a whitelist (no arbitrary attribute access). Backend
stdout is redirected to stderr so a stray print can never corrupt the
protocol stream.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from typing import Any


def _backend() -> Any:
    from .local import make_backend
    return make_backend()


def handle_request(backend: Any, method: str, args: dict) -> Any:
    """Dispatch one whitelisted method. Pure enough to unit-test with a
    fake backend (tests/test_rust_tui.py)."""
    args = args or {}
    if method == "auth_probe":
        # Same probe the Textual TUI runs on mount.
        try:
            ok = bool(backend.local_login() or backend.login_from_env())
        except Exception:
            ok = False
        return {"ok": ok, "username": getattr(backend, "username", "") or ""}
    if method == "login":
        result = backend.login(str(args.get("username", "")),
                               str(args.get("password", "")))
        out = dict(result) if isinstance(result, dict) else {"ok": True}
        out.setdefault("username", getattr(backend, "username", "") or "")
        return out
    if method == "overview_full":
        usage: dict = {}
        overview = backend.overview()
        try:
            usage = backend.harness_usage()
        except Exception:
            usage = {}
        return {"overview": overview, "usage": usage}
    if method == "monitoring":
        return {"live": backend.live(), "logs": backend.logs()}
    if method == "rooms":
        return backend.rooms()
    if method == "room_load":
        room_id = str(args["room_id"])
        detail: dict = {}
        try:
            detail = backend.room_detail(room_id)
        except Exception:
            detail = {}
        return {"timeline": backend.room_timeline(room_id),
                "tasks": backend.room_tasks(room_id),
                "approvals": backend.room_approvals(room_id),
                "detail": detail}
    if method == "room_create":
        return backend.room_create(str(args.get("title") or "New room"),
                                   str(args.get("cwd") or ""))
    if method == "room_post":
        return backend.room_post(str(args["room_id"]),
                                 str(args.get("content", "")))
    if method == "room_approval":
        return backend.room_approval(str(args["room_id"]),
                                     str(args["approval_id"]),
                                     str(args.get("decision", "")))
    if method == "room_stop_all":
        return backend.room_stop_all(str(args["room_id"]))
    if method == "launch_spec":
        from .launcher import launch_spec
        return launch_spec(str(args["harness"]),
                           str(args.get("mode") or "new"))
    raise ValueError(f"unknown bridge method {method!r}")


def serve(backend_factory: Callable[[], Any] = _backend,
          stdin: Any = None, proto: Any = None) -> int:
    backend = backend_factory()
    stdin = stdin if stdin is not None else sys.stdin
    proto = proto if proto is not None else sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            req_id = request.get("id")
            result = handle_request(backend, str(request.get("method", "")),
                                    request.get("args") or {})
            reply = {"id": req_id, "result": result}
        except Exception as exc:  # noqa: BLE001 - reported to the TUI
            reply = {"id": locals().get("req_id"), "error": str(exc)}
        proto.write(json.dumps(reply, default=str) + "\n")
        proto.flush()
    return 0


def main() -> int:
    # Protocol owns the real stdout; anything the backend prints goes
    # to stderr (drained by the Rust side, shown only under debug).
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return serve(proto=proto)


if __name__ == "__main__":
    raise SystemExit(main())
