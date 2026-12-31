"""Rust TUI (phase 6): bridge dispatch, Python-entry fallback, and a
pty end-to-end drive of the real binary against a fake bridge +
fake native harness (arrows/Enter, launch suspend/return, room post).
Cargo unit tests cover the state machine/render/room parity in Rust.
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from tui.bridge import handle_request, serve  # noqa: E402


class FakeBackend:
    username = "local"

    def __init__(self):
        self.calls = []

    def local_login(self):
        return True

    def login_from_env(self):
        return False

    def login(self, username, password):
        self.calls.append(("login", username))
        return {"ok": True}

    def overview(self):
        return {"live": {"reachable": True, "keys": {}}}

    def harness_usage(self):
        return {"harnesses": []}

    def live(self):
        return {"summary": {}, "requests": []}

    def logs(self):
        return {"lines": []}

    def rooms(self):
        return {"rooms": [{"id": "r1", "title": "room one"}]}

    def room_timeline(self, room_id):
        return {"items": [{"author": "hermes", "content": "hello"}]}

    def room_tasks(self, room_id):
        return {"board": {}}

    def room_approvals(self, room_id):
        return {"approvals": []}

    def room_detail(self, room_id):
        return {"room": {"title": "room one"}, "members": [], "budget": {}}

    def room_create(self, title, cwd=""):
        self.calls.append(("room_create", title))
        return {"room": {"id": "r2", "title": title}}

    def room_post(self, room_id, content):
        self.calls.append(("room_post", room_id, content))
        return {"ok": True}

    def room_approval(self, room_id, approval_id, decision):
        self.calls.append(("room_approval", room_id, approval_id, decision))
        return {"ok": True}

    def room_stop_all(self, room_id):
        self.calls.append(("room_stop_all", room_id))
        return {"ok": True}


def test_bridge_dispatch():
    backend = FakeBackend()
    assert handle_request(backend, "auth_probe", {}) == {
        "ok": True, "username": "local"}
    overview = handle_request(backend, "overview_full", {})
    assert overview["overview"]["live"]["reachable"] is True
    assert overview["usage"] == {"harnesses": []}
    load = handle_request(backend, "room_load", {"room_id": "r1"})
    assert load["timeline"]["items"][0]["content"] == "hello"
    assert load["detail"]["room"]["title"] == "room one"
    handle_request(backend, "room_post",
                   {"room_id": "r1", "content": "yo"})
    handle_request(backend, "room_approval",
                   {"room_id": "r1", "approval_id": "a1",
                    "decision": "always"})
    assert ("room_post", "r1", "yo") in backend.calls
    assert ("room_approval", "r1", "a1", "always") in backend.calls
    spec = handle_request(backend, "launch_spec",
                          {"harness": "codex", "mode": "resume"})
    assert spec["argv"][-1] == "resume" and "codex" in spec["argv"][0]
    assert ".local/bin" in spec["env"]["PATH"]
    with pytest.raises(ValueError):
        handle_request(backend, "os_system", {})


def test_bridge_serve_loop():
    backend = FakeBackend()
    stdin = io.StringIO(
        json.dumps({"id": 1, "method": "rooms", "args": {}}) + "\n"
        + json.dumps({"id": 2, "method": "nope", "args": {}}) + "\n")
    proto = io.StringIO()
    assert serve(lambda: backend, stdin=stdin, proto=proto) == 0
    replies = [json.loads(line) for line in proto.getvalue().splitlines()]
    assert replies[0]["result"]["rooms"][0]["id"] == "r1"
    assert "unknown bridge method" in replies[1]["error"]


@pytest.fixture(scope="module")
def cli():
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("_atlas_cli_tui", str(REPO / "atlas" / "bin" / "atlas"))
    spec = importlib.util.spec_from_loader("_atlas_cli_tui", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_cli_tui"] = mod
    loader.exec_module(mod)
    return mod


def _fake_binary(tmp_path, rc):
    script = tmp_path / "atlas-tui"
    script.write_text(f"#!/bin/sh\nexit {rc}\n")
    script.chmod(0o755)
    return script


def test_python_entry_fallback(cli, tmp_path, monkeypatch):
    # missing binary -> Python fallback
    monkeypatch.setenv("ATLAS_RUST_TUI_BIN", str(tmp_path / "missing"))
    monkeypatch.delenv("ATLAS_RUST_TUI", raising=False)
    monkeypatch.delenv("ATLAS_TUI_PYTHON", raising=False)
    assert cli._rust_tui_binary() is None
    assert cli._run_rust_tui() is None
    # exit 42 -> Python fallback; other codes are the TUI's own
    monkeypatch.setenv("ATLAS_RUST_TUI_BIN", str(_fake_binary(tmp_path, 42)))
    assert cli._run_rust_tui() is None
    monkeypatch.setenv("ATLAS_RUST_TUI_BIN", str(_fake_binary(tmp_path, 0)))
    assert cli._run_rust_tui() == 0
    monkeypatch.setenv("ATLAS_RUST_TUI_BIN", str(_fake_binary(tmp_path, 3)))
    assert cli._run_rust_tui() == 3
    # explicit opt-outs win even with a binary present
    monkeypatch.setenv("ATLAS_RUST_TUI", "0")
    assert cli._run_rust_tui() is None
    monkeypatch.delenv("ATLAS_RUST_TUI")
    monkeypatch.setenv("ATLAS_TUI_PYTHON", "1")
    assert cli._run_rust_tui() is None


def _binary():
    for candidate in (REPO / "rust" / "bin" / "atlas-tui",
                      REPO / "rust" / "target" / "release" / "atlas-tui"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def test_binary_health_and_non_tty_fallback():
    binary = _binary()
    if binary is None:
        pytest.skip("atlas-tui binary not built")
    health = subprocess.run([str(binary), "health"],
                            capture_output=True, text=True, timeout=10)
    assert health.stdout.strip() == "OK atlas-tui 0.1"
    # not a tty -> exit 42 so `atlas tui` falls back to Python
    run = subprocess.run([str(binary)], capture_output=True, text=True,
                         timeout=10)
    assert run.returncode == 42


FAKE_BRIDGE = '''
import json, os, sys
log = os.environ["FAKE_BRIDGE_LOG"]
harness = os.environ["FAKE_HARNESS"]
for line in sys.stdin:
    req = json.loads(line)
    method, args = req["method"], req.get("args") or {}
    with open(log, "a") as fh:
        fh.write(method + " " + json.dumps(args) + "\\n")
    result = {
        "auth_probe": {"ok": True, "username": "local"},
        "overview_full": {"overview": {
            "live": {"reachable": True, "keys": {"healthy": 1, "total": 1}},
            "metrics": {}, "runtime_provider": {"provider": "p", "model": "m"},
            "config": {}, "errors": [], "audit": []}, "usage": {}},
        "rooms": {"rooms": [{"id": "r1", "title": "room one"}]},
        "room_load": {"timeline": {"items": [
            {"author": "hermes", "content": "hello room", "seq": 1}]},
            "tasks": {"board": {}},
            "approvals": {"approvals": []},
            "detail": {"room": {"title": "room one"}, "members": [],
                       "budget": {"steps": 1}}},
        "launch_spec": {"argv": [harness], "cwd": "/tmp",
                        "env": {"PATH": "/usr/bin:/bin"}, "mode": "new"},
    }.get(method, {"ok": True})
    sys.stdout.write(json.dumps({"id": req.get("id"), "result": result}) + "\\n")
    sys.stdout.flush()
'''


def test_pty_arrows_launch_and_room_post(tmp_path):
    binary = _binary()
    if binary is None:
        pytest.skip("atlas-tui binary not built")
    pty = pytest.importorskip("pty")
    import fcntl
    import select
    import struct
    import termios
    import time

    bridge = tmp_path / "fake_bridge.py"
    bridge.write_text(FAKE_BRIDGE)
    log = tmp_path / "bridge.log"
    marker = tmp_path / "harness-ran"
    harness = tmp_path / "fake-claude"
    harness.write_text(f"#!/bin/sh\necho native-harness-ran\ntouch {marker}\n")
    harness.chmod(0o755)

    env = dict(os.environ)
    env.update({
        "ATLAS_REPO_ROOT": str(REPO),
        "ATLAS_TUI_BRIDGE_CMD": f"{sys.executable} {bridge}",
        "FAKE_BRIDGE_LOG": str(log),
        "FAKE_HARNESS": str(harness),
        "TERM": "xterm-256color",
    })
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ,
                struct.pack("HHHH", 42, 140, 0, 0))
    proc = subprocess.Popen([str(binary)], stdin=slave, stdout=slave,
                            stderr=slave, env=env, close_fds=True)
    os.close(slave)
    buf = b""

    def read_until(needle, timeout=15):
        nonlocal buf
        deadline = time.time() + timeout
        while needle.encode() not in buf:
            if time.time() > deadline:
                raise AssertionError(
                    f"never saw {needle!r}; tail: {buf[-2000:]!r}")
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                buf += chunk
        found, buf = buf, b""
        return found

    def send(data):
        os.write(master, data)
        time.sleep(0.35)

    try:
        read_until("1 healthy / 1 total")  # auth done + overview data in
        send(b"\x1b[B")          # Down -> Chat
        send(b"\r")              # Enter opens launcher, focus New
        read_until("Chat — native harness")
        send(b"\r")              # Enter launches native harness
        read_until("Back from Claude")
        assert marker.exists(), "native harness was not exec'd"
        send(b"\x1b")            # Esc back to sidebar
        time.sleep(0.3)
        send(b"\x1b[B")          # Down -> Multi-Chat
        send(b"\r")              # Enter room (full-screen)
        read_until("Atlas Room")
        send(b"yo")
        send(b"\r")              # post to room
        time.sleep(0.6)
        send(b"\x1b")            # Esc exits room
        time.sleep(0.3)
        send(b"q")
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)
    calls = log.read_text()
    assert "launch_spec" in calls
    assert 'room_post {"room_id": "r1", "content": "yo"}' in calls
