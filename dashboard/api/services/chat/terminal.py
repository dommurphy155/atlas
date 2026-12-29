"""Terminal service — real PTY-backed shell sessions.

Terminals live in-process, independent of any WebSocket client, so switching
tabs (or briefly disconnecting) doesn't kill the shell. Output is streamed to
the event hub; input flows back to the PTY master fd.
"""
from __future__ import annotations

import asyncio
import codecs
import os
import threading
import time
import uuid
from typing import Any

from . import store
from .events import hub
from .platform import Platform, PtyHandle, get_platform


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
        self._reader: threading.Thread | None = None

    def start_reader(self, loop: asyncio.AbstractEventLoop) -> None:
        # A reader with no loop cannot publish anything; fail closed instead of
        # letting the thread crash on a None loop.
        if loop is None:
            self.alive = False
            return

        def _pump() -> None:
            # Incremental decoder: per-chunk decode split multibyte UTF-8
            # sequences at chunk boundaries into replacement chars.
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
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
                text = decoder.decode(chunk)
                if not text:
                    continue
                try:
                    loop.call_soon_threadsafe(
                        hub.publish_terminal_bytes, self.id, text)
                except RuntimeError:
                    break  # loop closed
            self.alive = False
            try:
                loop.call_soon_threadsafe(
                    hub.publish_stream_event, self.id,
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
        """Kill off the caller's thread: platform.kill escalates
        TERM->KILL with grace waits and the reader join can block ~1s;
        doing either inline froze the event loop for every tab."""
        self.alive = False
        reader = self._reader

        def _teardown() -> None:
            try:
                self.platform.kill(self.handle)
            except Exception:  # noqa: BLE001
                pass
            if reader is not None and reader.is_alive() \
                    and reader is not threading.current_thread():
                reader.join(timeout=2.0)

        threading.Thread(target=_teardown, name=f"pty-kill-{self.id}",
                         daemon=True).start()


# Registry
_terminals: dict[str, Terminal] = {}
_lock = threading.Lock()


def _settings_cap() -> int:
    try:
        return max(0, min(int(store.get_settings().get("terminal_max", "6")), 64))
    except Exception:
        return 6


def _reap_dead_locked() -> int:
    """Drop registry entries whose process already exited. Caller holds _lock.

    Without this, shells that exited on their own (user typed `exit`, or the
    reader observed EOF) stayed in the registry forever, consuming cap.
    """
    dead = [tid for tid, t in _terminals.items() if not t.alive]
    for tid in dead:
        _terminals.pop(tid, None)
    return len(dead)


def owned_count(owner: str) -> int:
    with _lock:
        _reap_dead_locked()
        return sum(1 for t in _terminals.values() if t.owner == owner)


def restamp_owner(old_owner: str, new_owner: str) -> int:
    """Move every live PTY from ``old_owner`` to ``new_owner``.

    Companion to store.restamp_owner for in-memory terminals: if the
    owner key ever rotates, live shells must follow their chat rows or
    they become unreachable orphans. No-op when either key is empty or
    they already match.
    """
    if not old_owner or not new_owner or old_owner == new_owner:
        return 0
    moved = 0
    with _lock:
        _reap_dead_locked()
        for t in _terminals.values():
            if t.owner == old_owner:
                t.owner = new_owner
                moved += 1
    return moved


def _schedule_inputs(term: "Terminal",
                     inputs: list[tuple[float, str]]) -> None:
    """Type server-constructed keystrokes into a fresh PTY on a delay
    (Agents-tab native login: launch the agent, then its login
    command once the TUI is up). Stops if the terminal dies first."""
    def _run() -> None:
        start = time.monotonic()
        for delay, data in inputs:
            wait = start + max(0.0, delay) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if not term.alive:
                return
            try:
                term.write(data.encode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 — PTY may have just closed
                return
    threading.Thread(target=_run, name=f"pty-input-{term.id}",
                     daemon=True).start()


def create(cwd: str = "", shell: str = "", owner: str = "",
           initial_inputs: list[tuple[float, str]] | None = None,
           ) -> dict[str, Any]:
    with _lock:
        _reap_dead_locked()
        cap = _settings_cap()
        # Per-owner cap: one operator's leaked/foreign PTYs must never block
        # this owner from opening a terminal (the shipped +Terminal bug).
        # A hard global ceiling twice the per-owner cap still bounds total
        # processes on the box.
        mine = sum(1 for t in _terminals.values() if t.owner == owner)
        if owner and mine >= cap:
            return {"ok": False, "error": "terminal limit reached",
                    "code": "owner_limit", "limit": cap, "owned": mine}
        if len(_terminals) >= cap * 2:
            return {"ok": False, "error": "terminal limit reached",
                    "code": "global_limit", "limit": cap * 2,
                    "owned": mine}
        if not owner:
            # An unowned PTY could never be authorised, so do not create one.
            # (Checked BEFORE spawn: previously a shell was spawned and then
            # killed - wasted process, leaked fd window.)
            return {"ok": False, "error": "terminal owner is required"}
        plat = get_platform()
        chosen = shell or plat.default_shell()
        if not chosen:
            return {"ok": False, "error": "no shell found on this system"}
        tid = uuid.uuid4().hex
        actual_cwd = cwd or os.path.expanduser("~")
        try:
            handle = plat.spawn_pty(chosen, actual_cwd, cols=80, rows=24)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        term = Terminal(tid, chosen, actual_cwd, handle, plat)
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
    if initial_inputs:
        _schedule_inputs(term, initial_inputs)
    return {"ok": True, "id": tid, "shell": chosen, "cwd": actual_cwd}


_BG_LOOP: asyncio.AbstractEventLoop | None = None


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
    if t and isinstance(data, str):
        t.write(data[:65536].encode("utf-8", "replace"))


def resize(tid: str, cols: int, rows: int) -> None:
    t = _terminals.get(tid)
    if t:
        t.resize(max(10, min(int(cols), 500)), max(5, min(int(rows), 300)))


def kill(tid: str) -> bool:
    with _lock:
        t = _terminals.pop(tid, None)
    if t:
        t.kill()
        hub.forget(tid)
        return True
    return False


def list_terminals(owner: str = "") -> list[dict[str, Any]]:
    """List PTYs. With ``owner``, only that session's terminals are returned —
    the id/shell/cwd of a shell someone else opened is not the caller's to see.
    """
    with _lock:
        _reap_dead_locked()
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
