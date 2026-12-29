"""Tmux runtime."""

from .base import *
from .base import ServiceSpec, TailLogsMixin, _run_quiet, proxy_service_spec

# ---- tmux ----------------------------------------------------------------

TMUX_SESSION = "atlas"


class TmuxRuntime(TailLogsMixin):
    def __init__(self, env: RuntimeEnv, repo_root: Path, tmux_bin: str,
                 venv_py: Path, log_file: Path,
                 spec: ServiceSpec | None = None) -> None:
        self.env = env
        self.repo_root = repo_root
        self.tmux_bin = tmux_bin
        self.venv_py = venv_py
        self.spec = spec or proxy_service_spec(repo_root, venv_py, "atlas-proxy.service", log_file=log_file)
        self.log_file = self.spec.log_file or log_file
        self.session = self.spec.session_name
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
        # Generic spec env (incl. LISTEN_PORT via env_file_port_key for
        # the proxy) + colour for the tmux scrollback.
        env = dict(self.spec.resolved_env())
        env.setdefault("FORCE_COLOR", "1")
        env.setdefault("TERM", "xterm-256color")
        prefix = "".join(f"{k}={shlex_quote(str(val))} " for k, val in env.items())
        argv = " ".join(shlex_quote(a) for a in self.spec.argv)
        # No exec: exec replaces bash, leaving the pipeline with no
        # process to hold it — the session dies instantly on Linux.
        cmd = f"{prefix}{argv} 2>&1 | tee -a {shlex_quote(str(self.log_file))}"
        r = self._run(
            "new-session", "-d", "-s", self.session, "-c", str(self.spec.cwd),
            "bash", "-lc", cmd,
        )
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else f"{self.tmux_bin} failed")
        return True, f"started (tmux)"

    def stop(self) -> tuple[bool, str]:
        if not self.status()[0]:
            return True, "not running"
        r = self._run("kill-session", "-t", self.session)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else f"{self.tmux_bin} kill failed")
        return True, f"stopped (tmux)"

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

    def _pane_info(self) -> tuple[bool, str]:
        """(already piping pane output, pane start command)."""
        r = self._run("display-message", "-t", self.session, "-p",
                      "#{pane_pipe}\t#{pane_start_command}")
        if r is None or r.returncode != 0:
            return False, ""
        pipe, _, start_cmd = r.stdout.strip().partition("\t")
        return pipe == "1", start_cmd

    def logs(self, follow: bool = True) -> int:
        """Show the live pane, not just the log file.

        The log file only receives output when the session was started
        through ``start()`` (which tees). A proxy launched by hand in
        tmux — ``tmux new-session -d -s atlas '.venv/bin/python -m
        proxy.main'`` — never writes it, so tailing the file showed a
        stale run from hours ago while the real proxy logged happily
        in the pane. The pane scrollback is the truth whenever the
        session exists; the file is only the fallback for a stopped
        session (last run's output).
        """
        if not self.status()[0]:
            print(f"tmux session '{self.session}' is not running — "
                  f"showing last log file: {self.log_file}",
                  file=sys.stderr)
            return TailLogsMixin.logs(self, follow=follow)

        # History from the pane itself. -J joins wrapped lines, -e
        # keeps colours, -S -200 reaches into scrollback.
        r = self._run("capture-pane", "-t", self.session, "-p", "-e",
                      "-J", "-S", "-200")
        if r is None or r.returncode != 0:
            # Capture failed (old tmux clone?): file tail beats nothing.
            return TailLogsMixin.logs(self, follow=follow)
        lines = r.stdout.rstrip("\n").splitlines()
        # Drop trailing blank screen rows below the last output.
        while lines and not lines[-1].strip():
            lines.pop()
        for line in lines[-40:]:
            print(line, flush=True)
        if not follow:
            return 0

        # Follow live: make sure pane output reaches the log file,
        # then tail only what arrives from now on (-n 0 — history
        # already printed above). If start() teed, or a previous
        # `atlas logs` already opened the pipe, output is already
        # flowing there; otherwise open pipe-pane now and leave it
        # open, so the log file stays current after we exit too.
        piping, start_cmd = self._pane_info()
        teeing = str(self.log_file) in start_cmd
        if not piping and not teeing:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            self.log_file.touch(exist_ok=True)
            self._run("pipe-pane", "-t", self.session, "-o",
                      f"cat >> {shlex_quote(str(self.log_file))}")
        try:
            return subprocess.call(
                ["tail", "-n", "0", "-f", str(self.log_file)])
        except FileNotFoundError:
            return 1
        except KeyboardInterrupt:
            return 0

    def env_summary(self) -> dict:
        return {
            "mode": "tmux",
            "tmux_bin": self.tmux_bin,
            "session": self.session,
            "log_file": str(self.log_file),
        }


