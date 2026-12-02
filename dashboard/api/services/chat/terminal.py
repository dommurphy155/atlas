"""Terminal service — real PTY-backed shell sessions.

Terminals live in-process, independent of any WebSocket client, so switching
tabs (or briefly disconnecting) doesn't kill the shell. Output is streamed to
the event hub; input flows back to the PTY master fd.
"""
from __future__ import annotations

import asyncio
import os
import threading
import uuid
from typing import Any, Dict, Optional

from . import store
from .events import hub
from .platform import PtyHandle, Platform, get_platform


class Terminal:
    def __init__(self, tid: str, shell: str, cwd: str, handle: PtyHandle,
                 platform: Platform) -> None:
        self.id = tid
        self.shell = shell
        self.cwd = cwd
        self.handle = handle
        self.platform = platform
        self.alive = True
        self.streaming = False
        self.owner = ""
        self._reader: Optional[threading.Thread] = None

    def start_reader(self, loop: asyncio.AbstractEventLoop) -> None:
        # A reader with no loop cannot publish anything; fail closed instead of
        # letting the thread crash on a None loop.
        if loop is None:
            self.alive = False
            return

        def _pump() -> None:
            while self.alive:
                chunk = self.platform.read(self.handle)
                if not chunk:
                    # read() blocks up to a short timeout inside the platform
                    # layer, so an empty chunk is either "no data yet" or EOF.
                    # kill() may have landed while we were blocked — re-check.
                    if not self.alive or self.platform.poll(self.handle) is not None:
                        break
                    continue
                if not self.alive:
                    break
                text = chunk.decode("utf-8", "replace")
                try:
                    loop.call_soon_threadsafe(
                        hub.publish, self.id,
                        {"t": "terminal_output", "tid": self.id, "data": text})
                except RuntimeError:
                    break  # loop closed
            self.alive = False
            try:
                loop.call_soon_threadsafe(
                    hub.publish_event,
                    {"t": "terminal_exit", "tid": self.id,
                     "code": self.platform.poll(self.handle) or 0})
            except RuntimeError:
                pass

        self._reader = threading.Thread(target=_pump, name=f"pty-{self.id}",
                                        daemon=True)
        self._reader.start()
        self.streaming = True

    def write(self, data: bytes) -> None:
        self.platform.write(self.handle, data)

    def resize(self, cols: int, rows: int) -> None:
        self.platform.resize(self.handle, cols, rows)

    def kill(self) -> None:
        self.alive = False
        self.platform.kill(self.handle)
        # Join the reader so a closed tab does not leave a thread blocked in
        # read() holding the PTY fd.
        reader = self._reader
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)


# Registry
_terminals: Dict[str, Terminal] = {}
_lock = threading.Lock()


def _settings_cap() -> int:
    try:
        return int(store.get_settings().get("terminal_max", "6"))
    except Exception:
        return 6


def create(cwd: str = "", shell: str = "", owner: str = "") -> Dict[str, Any]:
    with _lock:
        if len(_terminals) >= _settings_cap():
            return {"ok": False, "error": "terminal limit reached"}
        plat = get_platform()
        chosen = shell or plat.default_shell()
        if not chosen:
            return {"ok": False, "error": "no shell found on this system"}
        tid = uuid.uuid4().hex
        try:
            handle = plat.spawn_pty(chosen, cwd or os.path.expanduser("~"),
                                    cols=80, rows=24)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        if not owner:
            # An unowned PTY could never be authorised, so do not create one.
            try:
                plat.kill(handle)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "error": "terminal owner is required"}
        term = Terminal(tid, chosen, cwd, handle, plat)
        term.owner = owner
        _terminals[tid] = term
    try:
        loop = asyncio.get_running_loop()
        term.start_reader(loop)
    except RuntimeError:
        # No running loop (shouldn't happen in an async endpoint) — the terminal
        # exists but won't stream until subscribed via a later call.
        pass
    if not term.streaming:
        # No loop in this thread (a sync caller, or a test): the PTY exists and
        # is listed, but nothing drains it yet. Attach a loop on first use
        # rather than leaking a shell the user can never see.
        try:
            # ``run_coroutine_threadsafe(...).result()`` returns the *coroutine
            # result* (None), not the loop — passing it here used to hand the
            # reader thread a null loop as soon as a sync caller created a
            # terminal. Pass the loop itself.
            term.start_reader(_background_loop())
        except Exception:  # noqa: BLE001
            with _lock:
                _terminals.pop(tid, None)
            term.kill()
            return {"ok": False, "error": "terminal could not start streaming"}
    return {"ok": True, "id": tid, "shell": chosen}


_BG_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _background_loop() -> asyncio.AbstractEventLoop:
    """A process-wide loop for PTY readers created outside the server loop."""
    global _BG_LOOP
    if _BG_LOOP is None or _BG_LOOP.is_closed():
        import threading as _t
        _BG_LOOP = asyncio.new_event_loop()
        t = _t.Thread(target=_BG_LOOP.run_forever, name="pty-loop", daemon=True)
        t.start()
    return _BG_LOOP


def write(tid: str, data: str) -> None:
    t = _terminals.get(tid)
    if t:
        t.write(data.encode("utf-8", "replace"))


def resize(tid: str, cols: int, rows: int) -> None:
    t = _terminals.get(tid)
    if t:
        t.resize(cols, rows)


def kill(tid: str) -> bool:
    with _lock:
        t = _terminals.pop(tid, None)
    if t:
        t.kill()
        hub.forget(tid)
        return True
    return False


def list_terminals(owner: str = "") -> list[Dict[str, Any]]:
    """List PTYs. With ``owner``, only that session's terminals are returned —
    the id/shell/cwd of a shell someone else opened is not the caller's to see.
    """
    with _lock:
        terms = list(_terminals.values())
    if owner:
        terms = [t for t in terms if t.owner == owner]
    return [{"id": t.id, "shell": t.shell, "cwd": t.cwd, "alive": t.alive}
            for t in terms]


def exists(tid: str) -> bool:
    """True when this process owns that PTY."""
    with _lock:
        return tid in _terminals


def owned_by(tid: str, owner: str) -> bool:
    """True when ``owner`` created that PTY.

    Existence alone is not authorization: ids are unguessable but must not be
    enough to attach to a shell (or inject keystrokes into it) that the caller
    did not open.
    """
    with _lock:
        term = _terminals.get(tid)
    # Fail closed: a PTY with no recorded owner is not adoptable by anyone.
    return bool(term and owner and term.owner == owner)


def kill_all() -> None:
    with _lock:
        terms = list(_terminals.values())
        _terminals.clear()
    for t in terms:
        t.kill()
        hub.forget(t.id)
