"""Nohup runtime (POSIX fallback)."""

import time

from .base import *
from .base import TailLogsMixin, pid_is_ours, proxy_launch_env

# ---- nohup (POSIX fallback) ----------------------------------------------

class NohupRuntime(TailLogsMixin):
    """Last mechanical fallback: nohup + pidfile. Foreground mode for manual."""

    def __init__(self, env: RuntimeEnv, repo_root: Path, venv_py: Path,
                 pid_file: Path, log_file: Path) -> None:
        self.env = env
        self.repo_root = repo_root
        self.venv_py = venv_py
        self.pid_file = pid_file
        self.log_file = log_file
        self.info = RuntimeInfo(
            mode="nohup",
            label="nohup (user process)",
            session="atlas-proxy",
            pid=None,
        )

    def start(self) -> tuple[bool, str]:
        if self.status()[0]:
            return True, f"already running (pid={self._pid()})"
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("ab") as fh:
            proc = subprocess.Popen(
                [str(self.venv_py), "-m", "proxy.main"],
                stdout=fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(self.repo_root),
                env=proxy_launch_env(self.repo_root),
                start_new_session=True,
            )
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        self.pid_file.write_text(str(proc.pid))
        return True, f"started (pid={proc.pid}, log={self.log_file})"

    def stop(self) -> tuple[bool, str]:
        pid = self._pid()
        if pid is None:
            self.pid_file.unlink(missing_ok=True)
            return True, "not running"
        # PID-reuse guard: a stale pidfile can name a stranger's process.
        # Never signal a PID whose identity we cannot confirm is ours.
        if not pid_is_ours(pid):
            self.pid_file.unlink(missing_ok=True)
            return True, (f"pidfile pid {pid} is not a live Atlas process "
                          "(stale/recycled) — cleared without signalling")
        try:
            os.kill(pid, 15)  # SIGTERM
        except ProcessLookupError:
            self.pid_file.unlink(missing_ok=True)
            return True, "not running"
        # Wait briefly for graceful exit
        for _ in range(20):
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                break
        else:
            try:
                os.kill(pid, 9)  # SIGKILL fallback
            except ProcessLookupError:
                pass
        self.pid_file.unlink(missing_ok=True)
        return True, f"stopped (pid={pid})"

    def status(self) -> tuple[bool, str]:
        pid = self._pid()
        if pid is None:
            return False, "not running"
        if not pid_is_ours(pid, allow_unverifiable=True):
            self.pid_file.unlink(missing_ok=True)
            return False, "not running"
        return True, f"running (pid={pid})"

    # logs(): TailLogsMixin (plain log-file tail)

    def _pid(self) -> int | None:
        if not self.pid_file.exists():
            return None
        try:
            return int(self.pid_file.read_text().strip())
        except (ValueError, OSError):
            return None

    def cleanup(self) -> None:
        """Best-effort: stop + remove pidfile. Never raises."""
        try:
            self.stop()
        except Exception:
            pass
        self.pid_file.unlink(missing_ok=True)

    def env_summary(self) -> dict:
        return {
            "mode": "nohup",
            "pid_file": str(self.pid_file),
            "log_file": str(self.log_file),
        }


