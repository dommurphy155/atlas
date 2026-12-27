"""Windows runtime (Task Scheduler logon task + detached process)."""

import time

from .base import *
from .base import (
    ServiceSpec,
    _popen_detached,
    proxy_service_spec,
    _run_quiet,
    _tail_text,
    data_dir,
    proxy_launch_env,
)


# ---- Windows Task Scheduler -------------------------------------------------
# Windows uses a detached process with a repo-scoped PID file.
# Windows supervisor that starts at login and survives reboot. The task action
# runs the spec argv; no admin required (per-user task).
class WindowsRuntime:
    TASK_NAME = "Atlas Proxy"

    def __init__(self, env: RuntimeEnv, repo_root: Path, service_name: str,
                 venv_py: Path, log_file: Path,
                 spec: ServiceSpec | None = None) -> None:
        self.env = env
        self.repo_root = repo_root
        self.service_name = service_name
        self.venv_py = venv_py
        self.spec = spec or proxy_service_spec(repo_root, venv_py, service_name, log_file=log_file)
        self.log_file = self.spec.log_file or log_file
        self.TASK_NAME = self.spec.task_name
        self.info = RuntimeInfo(
            mode="scheduled-task", label="detached proxy process",
            session="direct-process", pid=None,
        )

    def _data_dir(self) -> Path:
        """Canonical user-data dir (npm: ~/.atlas/data via ATLAS_DATA_DIR).

        Previously every method hardcoded ``repo_root / "data"``, which on
        npm installs wrote run.pid/startup.log into the IMMUTABLE install
        tree and disagreed with factory.py's data_dir() resolution — the
        dashboard then looked for the pidfile in ATLAS_DATA_DIR and never
        found it. One resolver everywhere now (runtime_pkg.base.data_dir).
        """
        return data_dir(self.repo_root)
        self.info = RuntimeInfo(
            mode="scheduled-task", label="detached proxy process",
            session="direct-process", pid=None,
        )

    def _pidfile(self) -> Path:
        return self.spec.pid_file or (self._data_dir() / "run.pid")

    def _action(self) -> str:
        # Run the proxy in the venv, detached, logging to file.
        return str(self.venv_py)

    def install(self) -> tuple[bool, str]:
        """Register a persistent per-user logon task, then start the proxy."""
        import subprocess

        data_dir = self._data_dir() if self.spec.env_file is not None else self._pidfile().parent
        data_dir.mkdir(parents=True, exist_ok=True)
        task_note = "logon task registered"

        if self.spec.env_file is not None:  # proxy: legacy wrapper via atlas CLI
            wrapper = data_dir / "atlas-start.cmd"
            cli = self.repo_root / "atlas" / "bin" / "atlas"
            startup_log = data_dir / "startup.log"
            body = (f'cd /d "{self.repo_root}"\r\n'
                    f'"{self.venv_py}" "{cli}" start >> "{startup_log}" 2>&1\r\n')
        else:
            wrapper = data_dir / f"{self.spec.name}-start.cmd"
            argv = " ".join(f'"{a}"' for a in self.spec.argv)
            body = f'cd /d "{self.spec.cwd}"\r\n{argv} >> "{self.log_file}" 2>&1\r\n'
        wrapper.write_text("@echo off\r\n" + body, encoding="utf-8", newline="")

        task_action = f'cmd.exe /d /c ""{wrapper}""'

        try:
            result = subprocess.run(
                [
                    "schtasks", "/Create", "/F",
                    "/SC", "ONLOGON",
                    "/TN", self.TASK_NAME,
                    "/TR", task_action,
                    "/RL", "LIMITED",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )

            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                task_note = f"logon task not registered ({detail}); no auto-start at login"

        except Exception as exc:
            task_note = f"logon task not registered ({exc}); no auto-start at login"

        ok, message = self.start()
        if not ok:
            return False, f"{'proxy' if self.spec.env_file is not None else self.spec.name} failed to start: {message}"

        return True, f"{task_note}; {message}"  # task_note carries any schtasks failure verbatim

    def _schtasks(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess | None:
        return _run_quiet(["schtasks", *args], timeout=10.0)

    def start(self) -> tuple[bool, str]:
        import subprocess

        pidfile = self._pidfile()
        if self.status()[0]:
            return True, f"already running (pid={pidfile.read_text().strip()})"

        pidfile.parent.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

        try:
            with self.log_file.open("ab") as log:
                flags = (
                    getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
                proc = _popen_detached(
                    list(self.spec.argv),
                    flags,
                    cwd=str(self.spec.cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    env={**os.environ, **self.spec.resolved_env(),
                         **({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
                            if self.spec.env_file is not None else {})},
                )
            pidfile.write_text(str(proc.pid), encoding="utf-8")
            # Do not report "started" blindly: confirm the process survives startup.
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                code = proc.poll()
                if code is not None:
                    pidfile.unlink(missing_ok=True)
                    return False, (
                        f"proxy exited during startup (exit code {code}); last log lines:\n"
                        f"{_tail_text(self.log_file)}"
                    )
                from .factory import check_health
                if check_health(timeout_s=0.5, url=self.spec.health_url, repo_root=self.repo_root)[0]:
                    return True, f"started and healthy (pid={proc.pid}, log={self.log_file})"
                time.sleep(0.5)
            return True, f"started, still warming up (pid={proc.pid}, log={self.log_file})"
        except Exception as exc:
            return False, f"could not start proxy: {type(exc).__name__}: {exc}"

    def stop(self) -> tuple[bool, str]:
        import subprocess

        pidfile = self._pidfile()
        try:
            pid = int(pidfile.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pidfile.unlink(missing_ok=True)
            return True, "not running"

        # PID-reuse guard: existence is not identity. A recycled PID
        # must never receive taskkill /T /F. Require the real command
        # line to name the proxy module (CIM-verified in base.py) —
        # "any python process" is not sufficient.
        from .base import pid_identity_ok
        if not pid_identity_ok(pid, markers=self.spec.identity_markers):
            pidfile.unlink(missing_ok=True)
            return True, (f"pidfile pid {pid} is not a live Atlas proxy "
                          "process (stale/recycled) — cleared without killing")
        # Check first so a stale PID does not make taskkill fail.
        running, status_message = self.status()
        if not running:
            if status_message == "not running":
                return True, status_message
            return False, status_message

        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0:
                detail = (
                    result.stderr.strip() or result.stdout.strip()
                    or f"could not stop PID {pid}"
                )

                # The process may have exited between status() and taskkill.
                still_running, after_status = self.status()
                if not still_running and after_status == "not running":
                    return True, f"already stopped (PID {pid})"
                if not still_running:
                    return False, f"{detail}; {after_status}"
                return False, detail

            pidfile.unlink(missing_ok=True)
            return True, f"stopped PID {pid}"
        except Exception as exc:
            return False, f"could not stop PID {pid}: {exc}"

    def status(self) -> tuple[bool, str]:
        import csv
        import io

        pidfile = self._pidfile()
        try:
            pid = int(pidfile.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pidfile.unlink(missing_ok=True)
            return False, "not running"

        # Do not use os.kill(pid, 0) on Windows: Windows signal handling
        # differs from POSIX and is not a safe process-existence check.
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"could not verify PID {pid}: {exc}"

        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            return False, detail or f"could not verify PID {pid}"

        try:
            rows = csv.reader(io.StringIO(result.stdout))
            running = any(
                len(row) > 1 and row[1].strip() == str(pid)
                for row in rows
            )
        except (csv.Error, OSError) as exc:
            return False, f"could not parse tasklist output: {exc}"

        if running:
            # Liveness alone is not identity: a recycled PID must not
            # report "running" and block start() forever. Require the
            # CIM command line to name the proxy (fail-closed).
            from .base import pid_identity_ok
            if not pid_identity_ok(pid, markers=self.spec.identity_markers):
                pidfile.unlink(missing_ok=True)
                return False, "not running"
            return True, f"running (pid={pid})"

        pidfile.unlink(missing_ok=True)
        return False, "not running"

    def logs(self, follow: bool = True) -> int:
        import time

        if not self.log_file.exists():
            print(f"No log file yet: {self.log_file}", file=sys.stderr)
            return 1

        try:
            print(f"[atlas] proxy process: {self.status()[1]}  (lines below are history from run.log, not live state)", flush=True)
            with self.log_file.open("r", encoding="utf-8", errors="replace") as log:
                lines = log.readlines()
                print("".join(lines[-40:]), end="")
                if follow:
                    while True:
                        line = log.readline()
                        if line:
                            print(line, end="", flush=True)
                        else:
                            time.sleep(0.25)
        except KeyboardInterrupt:
            return 0
        except OSError as exc:
            print(f"Could not read log: {exc}", file=sys.stderr)
            return 1
        return 0

    def cleanup(self) -> None:

        # Stop the running process before removing its login task.
        try:
            self.stop()
        except Exception:
            pass

        # Remove the persistent ONLOGON task; it must not survive uninstall.
        try:
            _run_quiet(["schtasks", "/Delete", "/TN", self.TASK_NAME, "/F"], timeout=10.0)
        except Exception:
            pass

        try:
            self._pidfile().unlink(missing_ok=True)
        except OSError:
            pass

    def env_summary(self) -> dict:
        return {"mode": "scheduled-task", "runtime": "detached-process"}


def run_powershell_local(script: str, timeout: float = 30.0) -> subprocess.CompletedProcess | None:
    """One-off PowerShell invocation used by the Windows runtime.

    Kept here (next to the only caller) so runtime.py stays import-safe on
    POSIX — the WindowsRuntime path is only taken on Windows.
    """
    from .base import _powershell_path
    ps = _powershell_path()
    if not ps:
        return None
    try:
        return subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "ByPass",
             "-Command", script],
            capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


