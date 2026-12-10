"""Tmux runtime."""

from .base import *
from .base import TailLogsMixin, _run_quiet, env_file_port

# ---- tmux ----------------------------------------------------------------

TMUX_SESSION = "atlas"


class TmuxRuntime(TailLogsMixin):
    def __init__(self, env: RuntimeEnv, repo_root: Path, tmux_bin: str,
                 venv_py: Path, log_file: Path) -> None:
        self.env = env
        self.repo_root = repo_root
        self.tmux_bin = tmux_bin
        self.venv_py = venv_py
        self.log_file = log_file
        self.session = TMUX_SESSION
        self.info = RuntimeInfo(
            mode="tmux",
            label=f"tmux ({Path(tmux_bin).name})",
            session=self.session,
            pid=None,
        )

    def _run(self, *args: str) -> subprocess.CompletedProcess | None:
        return _run_quiet([self.tmux_bin, *args], timeout=5.0)

    def start(self) -> tuple[bool, str]:
        if self.status()[0]:
            return True, f"already running in tmux session '{self.session}'"
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        # -d: detach. -s: session name. The proxy is launched inside the
        # tmux session so its stdout/stderr go to the tmux scrollback; we
        # ALSO tee to a log file for `atlas logs` to tail.
        # BOTH paths quoted: venv_py previously went unquoted into a
        # bash -lc string, so a repo path with spaces/semicolons broke
        # (or worse, executed) — log_file was already quoted.
        # tmux inherits this process's env, not the service .env — inject
        # the selected LISTEN_PORT explicitly or the proxy binds 8788 no
        # matter what `atlas ports` persisted.
        port = env_file_port(self.repo_root, "LISTEN_PORT")
        prefix = f"LISTEN_PORT={port} " if port is not None else ""
        cmd = (
            f"exec {prefix}{shlex_quote(str(self.venv_py))} -m proxy.main 2>&1 | "
            f"tee -a {shlex_quote(str(self.log_file))}"
        )
        r = self._run(
            "new-session", "-d", "-s", self.session, "-c", str(self.repo_root),
            "bash", "-lc", cmd,
        )
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else f"{self.tmux_bin} failed")
        return True, f"started in tmux session '{self.session}'"

    def stop(self) -> tuple[bool, str]:
        if not self.status()[0]:
            return True, "not running"
        r = self._run("kill-session", "-t", self.session)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else f"{self.tmux_bin} kill failed")
        return True, f"killed tmux session '{self.session}'"

    def cleanup(self) -> None:
        """Best-effort: kill the tmux session. Never raises."""
        try:
            self._run("kill-session", "-t", self.session)
        except Exception:
            pass

    def status(self) -> tuple[bool, str]:
        r = self._run("has-session", "-t", self.session)
        if r is None:
            return False, f"{self.tmux_bin} unavailable"
        return r.returncode == 0, \
            (f"running in tmux '{self.session}'" if r.returncode == 0 else "stopped")

    # logs(): TailLogsMixin (plain log-file tail)

    def env_summary(self) -> dict:
        return {
            "mode": "tmux",
            "tmux_bin": self.tmux_bin,
            "session": self.session,
            "log_file": str(self.log_file),
        }


