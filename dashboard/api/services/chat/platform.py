"""Platform abstraction for PTY terminals.

POSIX uses stdlib ``pty``; Windows uses ConPTY (via ``pywinpty`` if present).
Feature code calls ``get_platform().spawn_pty(...)`` — the only OS branch lives
here.
"""
from __future__ import annotations

import os
import shutil
import signal
import time
import subprocess
import sys
from typing import Any


class PtyHandle:
    """An opaque handle to a running PTY-backed process."""

    def __init__(self, pid: int, kind: str) -> None:
        self.pid = pid
        self.kind = kind  # "posix" | "winpty"
        self.master_fd: int | None = None     # POSIX
        self.proc: Any = None                          # subprocess / PtyProcess
        self.closed = False


class Platform:
    name = "base"

    def shell_candidates(self) -> list[str]:
        return []

    def default_shell(self) -> str | None:
        for c in self.shell_candidates():
            if shutil.which(c):
                return c
        return None

    def spawn_pty(self, shell: str, cwd: str, cols: int, rows: int) -> PtyHandle:
        raise NotImplementedError

    def read(self, h: PtyHandle, n: int = 65536) -> bytes:
        raise NotImplementedError

    def write(self, h: PtyHandle, data: bytes) -> None:
        raise NotImplementedError

    def resize(self, h: PtyHandle, cols: int, rows: int) -> None:
        raise NotImplementedError

    def kill(self, h: PtyHandle) -> None:
        raise NotImplementedError

    def poll(self, h: PtyHandle) -> int | None:
        """Return exit code if the process has exited, else None."""
        raise NotImplementedError


class PosixPlatform(Platform):
    name = "posix"

    def shell_candidates(self) -> list[str]:
        # Resolved absolute paths only (plus bare fallback names that
        # resolve): the route allowlist compares RESOLVED paths, so a
        # candidate that does not exist on this box (e.g. zsh when only
        # bash is installed) can never pass validation and fail at spawn.
        raw = [os.environ.get("SHELL", ""), "bash", "zsh", "sh", "fish"]
        out: list[str] = []
        for c in raw:
            if not c:
                continue
            resolved = shutil.which(c) or (c if os.path.isabs(c) and os.path.isfile(c) else None)
            if resolved:
                # Canonicalise: /bin/sh and /usr/bin/sh are the same shell
                # on merged-/usr systems; without this the route rejected
                # a perfectly valid candidate spelled the other way.
                canon = os.path.realpath(resolved)
                if canon not in out:
                    out.append(canon)
        return out

    def spawn_pty(self, shell: str, cwd: str, cols: int, rows: int) -> PtyHandle:
        import fcntl
        import pty
        import struct
        import termios

        master, slave = pty.openpty()
        # Set initial window size so line-oriented apps (vim, etc.) size right.
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(5,min(int(rows),300)), max(10,min(int(cols),500)), 0, 0))
        except OSError:
            pass
        try:
            proc = subprocess.Popen(
                [shell], stdin=slave, stdout=slave, stderr=slave,
                cwd=cwd or os.path.expanduser("~"),
                # Child gets its own session + controlling tty.
                preexec_fn=os.setsid, close_fds=True,
                env=self._child_env(cwd or os.path.expanduser("~")),
            )
        except BaseException:
            # Spawn failure must not leak the pty fds — the caller has no
            # handle yet and would never be able to close them.
            os.close(master)
            raise
        finally:
            os.close(slave)
        h = PtyHandle(proc.pid, "posix")
        h.master_fd = master
        h.proc = proc
        return h

    def _child_env(self, cwd: str = "") -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.path.expanduser("~"),
            "TERM": "xterm-256color",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "SHELL": os.environ.get("SHELL", "/bin/bash"),
            # PWD names the folder the shell actually opens in.
            "PWD": cwd or os.path.expanduser("~"),
        }
        return env

    def read(self, h: PtyHandle, n: int = 65536) -> bytes:
        fd = h.master_fd
        if fd is None:
            return b""
        try:
            # Wait for readability instead of spinning: the reader thread parks
            # here until the child writes (or the 0.5s EOF check ticks over).
            import select
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                return b""
            return os.read(fd, n)
        except OSError:
            return b""

    def write(self, h: PtyHandle, data: bytes) -> None:
        # Partial-write loop: one os.write may accept only part of a large
        # paste; dropping the rest silently truncated terminal input.
        if h.master_fd is None:
            return
        view = memoryview(data)
        while view:
            try:
                n = os.write(h.master_fd, view)
            except (BlockingIOError, InterruptedError):
                time.sleep(0.01)
                continue
            except OSError:
                return
            if n <= 0:
                return
            view = view[n:]

    def resize(self, h: PtyHandle, cols: int, rows: int) -> None:
        import fcntl
        import struct
        import termios
        cols = max(10, min(int(cols), 500))
        rows = max(5, min(int(rows), 300))
        if h.master_fd is None:
            return
        try:
            fcntl.ioctl(h.master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(5,min(int(rows),300)), max(10,min(int(cols),500)), 0, 0))  # type: ignore[arg-type]
        except OSError:
            pass

    def kill(self, h: PtyHandle) -> None:
        """TERM the group, grace, KILL the group, reap. Synchronous —
        callers on an event loop must run this in a thread (terminal.kill
        does). Previously SIGTERM-only with no wait: shells ignoring TERM
        lived forever and exited children stayed zombies."""
        if h.closed:
            return
        h.closed = True
        proc = h.proc
        if proc is not None and proc.poll() is None:
            for sig, grace in ((signal.SIGTERM, 1.0),
                               (getattr(signal, "SIGKILL", signal.SIGTERM), 1.0)):
                try:
                    os.killpg(os.getpgid(h.pid), sig)
                except OSError:
                    try:
                        proc.send_signal(sig)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    proc.wait(timeout=grace)
                    break
                except Exception:  # noqa: BLE001 - timeout: escalate
                    continue
        elif proc is not None:
            try:
                proc.wait(timeout=0.5)  # reap
            except Exception:  # noqa: BLE001
                pass
        try:
            if h.master_fd is not None:
                os.close(h.master_fd)
        except OSError:
            pass
        h.master_fd = None

    def poll(self, h: PtyHandle) -> int | None:
        if h.proc is None:
            return None
        return h.proc.poll()


class WindowsPlatform(Platform):
    name = "windows"

    def shell_candidates(self) -> list[str]:
        return ["pwsh", "powershell", "cmd"]

    def spawn_pty(self, shell: str, cwd: str, cols: int, rows: int) -> PtyHandle:
        try:
            from winpty import PtyProcess  # type: ignore
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "Terminal support on Windows needs the 'pywinpty' package "
                "(ConPTY). Install it with: pip install pywinpty") from e
        proc = PtyProcess.spawn(shell, dimensions=(rows, cols),
                                cwd=cwd or os.path.expanduser("~"))
        h = PtyHandle(getattr(proc, "pid", 0), "winpty")
        h.proc = proc
        return h

    def read(self, h: PtyHandle, n: int = 65536) -> bytes:
        try:
            data = h.proc.read(n)
            return data.encode("utf-8", "replace") if isinstance(data, str) else data
        except Exception:  # noqa: BLE001
            return b""

    def write(self, h: PtyHandle, data: bytes) -> None:
        try:
            h.proc.write(data.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            pass

    def resize(self, h: PtyHandle, cols: int, rows: int) -> None:
        cols = max(10, min(int(cols), 500))
        rows = max(5, min(int(rows), 300))
        try:
            h.proc.setwinsize(rows, cols)
        except Exception:  # noqa: BLE001
            pass

    def kill(self, h: PtyHandle) -> None:
        if h.closed:
            return
        h.closed = True
        try:
            h.proc.terminate(force=True)
        except Exception:  # noqa: BLE001
            pass
        # Reap so the ConPTY child does not linger as a zombie handle.
        for _ in range(20):
            try:
                if not h.proc.isalive():
                    break
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.05)

    def poll(self, h: PtyHandle) -> int | None:
        try:
            if h.proc and h.proc.isalive():
                return None
            rc = getattr(h.proc, "exitstatus", None)
            # pywinpty leaves exitstatus None while alive; 0 or an int once dead.
            return rc if isinstance(rc, int) else 0
        except Exception:  # noqa: BLE001
            return 0


def get_platform() -> Platform:
    return WindowsPlatform() if sys.platform == "win32" else PosixPlatform()
