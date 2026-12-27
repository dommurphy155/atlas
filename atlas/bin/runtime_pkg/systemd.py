"""Systemd runtimes: system unit (env-gated opt-in) and systemd --user."""

from .base import *
from .base import (
    ServiceSpec,
    _run_quiet,
    proxy_service_spec,
    data_dir_override,
    env_file_path,
)

# ---- systemd (system) -----------------------------------------------------

# System-level systemd drives systemctl via sudo (or as root), so the
# persisted "mode": "systemd" string alone must never authorise it: anyone
# who can write data/runtime.json (or the dashboard process that honours
# it) could otherwise escalate to sudo systemctl on the next lifecycle
# action. Require an explicit operator opt-in in the *process
# environment* — ATLAS_ALLOW_SYSTEM_SYSTEMD=1 set in the invoking shell
# or the service's Environment= line. data/runtime.json cannot set it.
ALLOW_SYSTEM_SYSTEMD_ENV = "ATLAS_ALLOW_SYSTEM_SYSTEMD"


def _systemd_quote(value: str) -> str:
    """Quote one systemd word (ExecStart arg / path) for a unit file.

    systemd splits values on whitespace and honours double quotes and
    backslash escapes (and %-specifiers). A path containing a space
    (``/home/jane doe/...``) previously produced a unit that tried to
    exec the path's first word. Quote when the value contains
    whitespace, quotes, backslashes, or '%'; escape embedded quotes,
    backslashes, and percent as systemd specifies (\\% for a literal %).
    """
    s = str(value)
    if not any(c.isspace() or c in '"\\%' for c in s):
        return s
    esc = s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "\\%")
    return '"' + esc + '"'


def _systemd_env_assignment(name: str, value: str) -> str:
    """Render one Environment=NAME=value line with correct quoting.

    systemd parses Environment= as whitespace-separated assignments and
    honours double quotes around the WHOLE assignment. Nesting a quoted
    value inside the quoted assignment (the old form) is malformed.
    Escape like _systemd_quote but for the full NAME=value token.
    """
    token = f"{name}={value}"
    if not any(c.isspace() or c in '"\\%' for c in token):
        return token
    esc = token.replace("\\", "\\\\").replace('"', '\\"').replace("%", "\\%")
    return '"' + esc + '"'


def _system_systemd_allowed(env: RuntimeEnv | None = None) -> bool:
    """Operator opt-in for system systemd.

    The env var exists to stop a *non-root* caller from being escalated
    via a tampered data/runtime.json into driving `sudo systemctl`.
    When already root there is no privilege boundary to cross, so the
    persisted choice alone (plus an installed unit, checked separately
    in _mode_usable) is sufficient.
    """
    if env is not None:
        if env.is_root:
            return True
        # Explicit non-root env: only the env opt-in authorises (never the
        # ambient euid — a root test runner must not leak privilege into a
        # simulated non-root environment).
        return os.environ.get(ALLOW_SYSTEM_SYSTEMD_ENV, "") == "1"
    if os.geteuid() == 0:
        return True
    return os.environ.get(ALLOW_SYSTEM_SYSTEMD_ENV, "") == "1"


class SystemdRuntime:
    def __init__(self, env: RuntimeEnv, repo_root: Path, service_name: str,
                 venv_py: Path, spec: ServiceSpec | None = None) -> None:
        self.env = env
        self.repo_root = repo_root
        # Strip any directory components / traversal sequences: service_name
        # flows into a filesystem path (unit_path) and may originate from the
        # ATLAS_SERVICE_NAME env var. Path(...).name neutralises both.
        self.spec = spec or proxy_service_spec(repo_root, venv_py, service_name)
        self.service_name = Path(self.spec.unit_name).name
        self.venv_py = venv_py
        self.info = RuntimeInfo(
            mode="systemd",
            label="systemd",
            session=service_name,
            pid=None,
        )

    def _sudo_prefix(self) -> list[str]:
        # Do not use --non-interactive: a normal sudo user may need to enter
        # their password during installation or service management.
        return [] if self.env.is_root else ["sudo"]

    def _authorized(self) -> bool:
        # Defence in depth: _mode_usable() already gates selection, but
        # re-check at use time so a directly-constructed SystemdRuntime
        # (or a future caller) cannot drive sudo systemctl without the
        # operator's environment opt-in.
        return _system_systemd_allowed(self.env)

    def _run(self, *args: str) -> subprocess.CompletedProcess | None:
        cmd = self._sudo_prefix() + ["systemctl", *args]
        return _run_quiet(cmd, timeout=10.0)

    def install(self) -> tuple[bool, str]:
        if not self._authorized():
            return False, (
                f"system systemd not authorised: set {ALLOW_SYSTEM_SYSTEMD_ENV}=1 "
                "in the invoking environment to opt in"
            )
        env_lines = "".join(
            f"Environment={_systemd_env_assignment(k, str(v))}\n"
            for k, v in self.spec.env.items())
        override = data_dir_override()
        if override and self.spec.env_file is not None:
            # npm: the unit does not inherit the shim's environment, so the
            # canonical data dir must be written into the unit explicitly.
            env_lines += f"Environment={_systemd_env_assignment('ATLAS_DATA_DIR', override)}\n"
        env_file_line = (f"EnvironmentFile=-{_systemd_quote(str(self.spec.env_file))}\n"
                         if self.spec.env_file is not None else "")
        exec_start = " ".join(_systemd_quote(a) for a in self.spec.argv)
        unit = f"""[Unit]
Description={self.spec.description}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={_systemd_quote(str(self.spec.cwd))}
ExecStart={exec_start}
Restart=on-failure
RestartSec=5
StandardOutput={"append:" + str(self.spec.log_file) if self.spec.log_file else "journal"}
StandardError={"append:" + str(self.spec.log_file) if self.spec.log_file else "journal"}
{env_lines}{env_file_line}

[Install]
WantedBy=multi-user.target
"""
        unit_path = Path("/etc/systemd/system") / self.service_name if os.name != "nt" else Path(self.repo_root) / self.service_name
        tmp = data_dir(self.repo_root) / f".{self.service_name}.tmp"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(unit)

        try:
            self._run("stop", self.service_name)
            install = self._sudo_prefix() + [
                "install", "-m", "644", str(tmp), str(unit_path)
            ]
            ir = _run_quiet(install, timeout=10.0)
            if ir is None or ir.returncode != 0:
                return False, ir.stderr.strip() if ir else "failed to install systemd unit"

            rr = self._run("daemon-reload")
            if rr is None or rr.returncode != 0:
                return False, rr.stderr.strip() if rr else "systemctl daemon-reload failed"

            er = self._run("enable", self.service_name)
            if er is None or er.returncode != 0:
                return False, er.stderr.strip() if er else "systemctl enable failed"

            sr = self._run("start", self.service_name)
            if sr is None or sr.returncode != 0:
                return False, sr.stderr.strip() if sr else "systemctl start failed"

            return True, f"installed and started {self.service_name}"
        finally:
            tmp.unlink(missing_ok=True)

    def cleanup(self) -> None:
        """Best-effort: stop + disable + remove the unit. Never raises."""
        if not self._authorized():
            return
        try:
            self._run("disable", "--now", self.service_name)
        except Exception:
            pass
        unit_path = Path("/etc/systemd/system") / self.service_name if os.name != "nt" else Path(self.repo_root) / self.service_name
        if unit_path.exists():
            install = self._sudo_prefix() + ["rm", "-f", str(unit_path)]
            _run_quiet(install, timeout=5.0)
        try:
            self._run("daemon-reload")
        except Exception:
            pass

    def start(self) -> tuple[bool, str]:
        if not self._authorized():
            return False, f"system systemd not authorised: set {ALLOW_SYSTEM_SYSTEMD_ENV}=1"
        r = self._run("start", self.service_name)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "systemctl not available")
        return True, f"started {self.service_name}"

    def stop(self) -> tuple[bool, str]:
        if not self._authorized():
            return False, f"system systemd not authorised: set {ALLOW_SYSTEM_SYSTEMD_ENV}=1"
        r = self._run("stop", self.service_name)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "systemctl not available")
        return True, f"stopped {self.service_name}"

    def status(self) -> tuple[bool, str]:
        r = self._run("is-active", self.service_name)
        if r is None:
            return False, "systemctl unavailable"
        active = r.stdout.strip() == "active"
        return active, r.stdout.strip()

    def logs(self, follow: bool = True) -> int:
        if not self._authorized():
            return 1
        # -o cat: default journalctl strips the ANSI colours the proxy
        # emits to the journal; cat preserves them verbatim.
        cmd = ["journalctl", "-u", self.service_name, "--no-pager", "-o", "cat"]
        if follow:
            cmd.append("-f")
        # journalctl usually needs sudo for system units
        cmd = self._sudo_prefix() + cmd
        try:
            return subprocess.call(cmd)
        except FileNotFoundError:
            return 1

    def env_summary(self) -> dict:
        return {"mode": "systemd", "service_name": self.service_name}


# ---- systemd --user -------------------------------------------------------

class SystemdUserRuntime:
    def __init__(self, env: RuntimeEnv, repo_root: Path, service_name: str,
                 venv_py: Path, spec: ServiceSpec | None = None) -> None:
        self.env = env
        self.repo_root = repo_root
        # Strip directory components / traversal (see SystemdRuntime above).
        self.spec = spec or proxy_service_spec(repo_root, venv_py, service_name)
        self.service_name = Path(self.spec.unit_name).name
        self.venv_py = venv_py
        self.info = RuntimeInfo(
            mode="systemd-user",
            label="systemd --user",
            session=service_name,
            pid=None,
        )

    def _run(self, *args: str) -> subprocess.CompletedProcess | None:
        cmd = ["systemctl", "--user", *args]
        return _run_quiet(cmd, timeout=10.0)

    def install(self) -> tuple[bool, str]:
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_path = unit_dir / self.service_name

        env_lines = "".join(
            f"Environment={_systemd_env_assignment(k, str(v))}\n"
            for k, v in self.spec.env.items())
        override = data_dir_override()
        if override and self.spec.env_file is not None:
            # npm: keep the unit pointed at the canonical data dir.
            env_lines += f"Environment={_systemd_env_assignment('ATLAS_DATA_DIR', override)}\n"
        env_file_line = (f"EnvironmentFile=-{_systemd_quote(str(self.spec.env_file))}\n"
                         if self.spec.env_file is not None else "")
        exec_start = " ".join(_systemd_quote(a) for a in self.spec.argv)
        unit = f"""[Unit]
Description={self.spec.description}
After=network-online.target

[Service]
Type=simple
WorkingDirectory={_systemd_quote(str(self.spec.cwd))}
ExecStart={exec_start}
Restart=on-failure
RestartSec=5
StandardOutput={"append:" + str(self.spec.log_file) if self.spec.log_file else "journal"}
StandardError={"append:" + str(self.spec.log_file) if self.spec.log_file else "journal"}
{env_lines}{env_file_line}

[Install]
WantedBy=default.target
"""

        unit_dir.mkdir(parents=True, exist_ok=True)
        if self.spec.log_file is not None:
            self.spec.log_file.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit)

        r = self._run("daemon-reload")
        if r is None or r.returncode != 0:
            return False, r.stderr.strip() if r else "systemctl --user daemon-reload failed"

        r = self._run("enable", self.service_name)
        if r is None or r.returncode != 0:
            return False, r.stderr.strip() if r else "systemctl --user enable failed"

        r = self._run("start", self.service_name)
        if r is None or r.returncode != 0:
            return False, r.stderr.strip() if r else "systemctl --user start failed"

        return True, f"installed and started {self.service_name}"

    def cleanup(self) -> None:
        """Best-effort: stop + disable + remove the user unit. Never raises."""
        try:
            self._run("disable", "--now", self.service_name)
        except Exception:
            pass
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_path = unit_dir / self.service_name
        if unit_path.exists():
            try:
                unit_path.unlink()
            except OSError:
                pass
        try:
            self._run("daemon-reload")
        except Exception:
            pass

    def start(self) -> tuple[bool, str]:
        r = self._run("start", self.service_name)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "systemctl --user unavailable")
        return True, f"started {self.service_name}"

    def stop(self) -> tuple[bool, str]:
        r = self._run("stop", self.service_name)
        if r is None or r.returncode != 0:
            return False, (r.stderr.strip() if r else "systemctl --user unavailable")
        return True, f"stopped {self.service_name}"

    def status(self) -> tuple[bool, str]:
        r = self._run("is-active", self.service_name)
        if r is None:
            return False, "systemctl --user unavailable"
        active = r.stdout.strip() == "active"
        return active, r.stdout.strip()

    def logs(self, follow: bool = True) -> int:
        # -o cat preserves ANSI colours (see SystemdRuntime.logs).
        cmd = ["journalctl", "--user", "-u", self.service_name, "--no-pager", "-o", "cat"]
        if follow:
            cmd.append("-f")
        try:
            return subprocess.call(cmd)
        except FileNotFoundError:
            return 1

    def env_summary(self) -> dict:
        return {"mode": "systemd-user", "service_name": self.service_name}


