"""Runtime base: data-dir/env resolution, environment detection, the Runtime protocol, shared helpers."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol


# ---------------------------------------------------------------------------
# Data directory (npm distribution only)
# ---------------------------------------------------------------------------
def data_dir_override() -> str | None:
    """Canonical user-data dir when the npm shim set ATLAS_DATA_DIR.

    The npm distribution keeps user data in ~/.atlas/data, outside the
    immutable install tree. A GitHub install leaves the variable unset, so
    every branch below is inert there and the repo-local data/ dir is used.
    """
    value = os.environ.get("ATLAS_DATA_DIR")
    return value or None


def data_dir(repo_root: Path) -> Path:
    """Resolve the user-data directory for this install."""
    override = data_dir_override()
    return Path(override) if override else repo_root / "data"


def env_file_path(repo_root: Path) -> Path:
    """Resolve the ``.env`` file every Atlas process must read/write.

    Single source of truth, in priority order:

    1. ``ATLAS_ENV_FILE`` — set explicitly by the npm shim
       (``npm/bin/atlas.js`` → ``~/.atlas/data/.env``).
    2. ``ATLAS_DATA_DIR/.env`` — when the npm data dir is in effect.
    3. ``<repo>/.env`` — GitHub installs.

    Previously each writer hardcoded ``<repo>/.env`` while the dashboard
    read ``ATLAS_ENV_FILE``, so on npm installs port changes landed in the
    immutable install tree and were silently discarded on upgrade.
    Generated systemd units must point ``EnvironmentFile=`` here too.
    """
    explicit = os.environ.get("ATLAS_ENV_FILE")
    if explicit:
        return Path(explicit)
    if os.environ.get("ATLAS_DATA_DIR"):
        return data_dir(repo_root) / ".env"
    return repo_root / ".env"


def env_file_port(repo_root: Path, key: str) -> int | None:
    """Read an integer KEY from the resolved .env, or None.

    The non-systemd launchers (tmux/nohup/windows/launchd) cannot inject
    ``EnvironmentFile=``; they pass this value explicitly so the proxy
    binds the port ``atlas ports`` selected instead of the compiled-in
    8788 default. .env outranks the ambient shell env here, exactly as it
    does in the port resolvers.
    """
    try:
        for ln in env_file_path(repo_root).read_text(
                encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if s.startswith(f"{key}="):
                v = s.split("=", 1)[1].strip()
                if v.isdigit() and 1 <= int(v) <= 65535:
                    return int(v)
    except OSError:
        pass
    return None


def proxy_launch_env(repo_root: Path, base: dict | None = None) -> dict:
    """Child environment for proxy.main: os.environ + .env LISTEN_PORT.

    Only LISTEN_PORT is overridden — every other setting already reaches
    the proxy via the service's EnvironmentFile or the ambient env, and
    re-implementing .env parsing for the whole file here would create a
    second, drifting surface.
    """
    env = dict(os.environ if base is None else base)
    port = env_file_port(repo_root, "LISTEN_PORT")
    if port is not None:
        env["LISTEN_PORT"] = str(port)
    return env


def load_runtime():
    """Load this module by file location, without mutating ``sys.path``.

    Replaces the four divergent ``sys.path.insert(...); import runtime``
    loaders (setup/_supervisor, atlas CLI, dashboard runtime_service,
    ports_cli). Loading by path works identically for GitHub checkouts
    and npm installs, and never pollutes the long-lived dashboard's
    import path. Cached in ``sys.modules`` under a private name so
    repeated calls return the same module object.
    """
    import importlib.util
    name = "_atlas_runtime"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, Path(__file__))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load runtime from {Path(__file__)}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Environment detection
# ---------------------------------------------------------------------------

OSFamily = Literal["linux", "macos", "windows", "other"]
RuntimeMode = Literal["systemd", "systemd-user", "tmux", "nohup", "manual",
                      "launchd", "scheduled-task"]

# Tmux-equivalent binaries (tmux itself + native Windows clones).
TMUX_BINARIES = ("tmux", "psmux", "tmuxw", "lumux", "qscn", "wmux")


@dataclass
class RuntimeEnv:
    """Snapshot of the host environment relevant to runtime selection.

    Frozen after detection — all fields are read-only facts, not preferences.
    """
    os: OSFamily
    is_root: bool
    sudo_works: bool
    has_systemctl: bool
    systemd_pid1: bool
    has_user_systemd: bool
    has_loginctl: bool
    tmux_bin: str | None  # first tmux-equivalent on PATH
    has_nohup: bool
    has_launchctl: bool = False  # macOS launchd availability
    has_tasklist: bool = False  # Windows schtasks availability

    # Convenience derivations
    @property
    def systemd_system_usable(self) -> bool:
        # Atlas is sudo-free by default: the system-level systemd unit
        # (which requires sudo to install/remove) is never auto-selected.
        # Driving an already-installed system unit after an explicit
        # per-install opt-in is handled separately in _mode_usable().
        return False

    @property
    def systemd_user_usable(self) -> bool:
        # Root can also use systemd --user if a user bus exists
        # (e.g. via logind). Non-root needs XDG_RUNTIME_DIR set.
        if self.os != "linux" or not self.has_systemctl:
            return False
        if not self.has_user_systemd:
            return False
        # Verify the user bus is actually reachable by checking
        # if the runtime directory exists and systemctl --user
        # can communicate with it.
        if self.is_root:
            # Root: check for a user bus (logind session).
            # XDG_RUNTIME_DIR may or may not be set for root.
            xdg = os.environ.get("XDG_RUNTIME_DIR", "")
            if not xdg:
                try:
                    xdg = f"/run/user/{os.getuid()}"
                except AttributeError:
                    return False
            return Path(xdg).is_dir() and self.has_loginctl
        # Non-root: XDG_RUNTIME_DIR must be set and valid.
        xdg = os.environ.get("XDG_RUNTIME_DIR", "")
        if not xdg:
            try:
                xdg = f"/run/user/{os.getuid()}"
            except AttributeError:
                return False
        return bool(xdg and Path(xdg).is_dir())

    @property
    def tmux_usable(self) -> bool:
        return self.tmux_bin is not None

    @property
    def nohup_usable(self) -> bool:
        return self.os in ("linux", "macos", "other") and self.has_nohup

    @property
    def launchd_usable(self) -> bool:
        # macOS native supervisor — auto-starts at login, survives reboot.
        return self.os == "macos" and self.has_launchctl

    @property
    def scheduled_task_usable(self) -> bool:
        # Windows Task Scheduler — auto-starts at log-on, survives reboot.
        return self.os == "windows" and self.has_tasklist


def detect_os() -> OSFamily:
    sysname = platform.system().lower()
    if sysname == "linux":
        return "linux"
    if sysname == "darwin":
        return "macos"
    if sysname in ("windows", "win32"):
        return "windows"
    return "other"


def _run_quiet(cmd: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def _find_tmux() -> str | None:
    for b in TMUX_BINARIES:
        p = shutil.which(b)
        if p:
            return p
    return None


def detect_env() -> RuntimeEnv:
    """Snapshot of the current host — pure, no side effects, no I/O."""
    os_name = detect_os()
    is_root = False
    try:
        is_root = (os.geteuid() == 0)  # POSIX
    except AttributeError:
        # Windows — no geteuid. Check for Administrator via net session.
        r = _run_quiet(["net", "session"], timeout=2.0)
        is_root = bool(r and r.returncode == 0)

    # sudo_works is kept for backwards compatibility with persisted runtime
    # state (data/runtime.json) but is no longer used to select a runtime.
    # Atlas is sudo-free: the system-level systemd unit is never selected.
    sudo_works = bool(shutil.which("sudo"))

    has_systemctl = shutil.which("systemctl") is not None

    # systemd as PID 1 — the canonical "systemd is the system manager" check.
    systemd_pid1 = os_name == "linux" and Path("/proc/1/comm").exists() \
        and Path("/proc/1/comm").read_text().strip() == "systemd"

    # Per-user systemd: needs XDG_RUNTIME_DIR=/run/user/<uid> + systemctl --user
    # reachable. loginctl is a useful proxy for "is there a login session".
    has_user_systemd = False
    has_loginctl = shutil.which("loginctl") is not None
    if os_name == "linux" and has_systemctl and not is_root:
        xdg = os.environ.get("XDG_RUNTIME_DIR", "")
        if not xdg:
            try:
                xdg = f"/run/user/{os.getuid()}"
            except AttributeError:
                xdg = ""
        if xdg and Path(xdg).is_dir():
            r = _run_quiet(["systemctl", "--user", "is-active", "atlas-proxy.service"])
            # Don't require the service to exist; just require the call to not
            # fail with "Failed to connect to bus".
            if r and "Failed to connect" not in (r.stderr or ""):
                has_user_systemd = True

    tmux_bin = _find_tmux()
    # macOS launchd (native auto-start / supervisor).
    has_launchctl = os_name == "macos" and shutil.which("launchctl") is not None
    # Windows Task Scheduler (native auto-start / supervisor).
    has_tasklist = os_name == "windows" and shutil.which("schtasks") is not None
    # Windows: also check PATHEXT-less exe names; shutil.which handles that.

    # nohup is a shell builtin on some shells but also a binary on most
    # unix systems. Test for the binary form. Windows has no equivalent —
    # we'd never invoke nohup there.
    has_nohup = os_name in ("linux", "macos", "other") and shutil.which("nohup") is not None

    return RuntimeEnv(
        os=os_name,
        is_root=is_root,
        sudo_works=sudo_works,
        has_systemctl=has_systemctl,
        systemd_pid1=systemd_pid1,
        has_user_systemd=has_user_systemd,
        has_loginctl=has_loginctl,
        has_launchctl=has_launchctl,
        has_tasklist=has_tasklist,
        tmux_bin=tmux_bin,
        has_nohup=has_nohup,
    )


# ---------------------------------------------------------------------------
# Runtime-mode implementations
# ---------------------------------------------------------------------------
#
# A Runtime is a strategy for managing the proxy process: start it, stop it,
# check if it's running, and surface its logs. Each impl is small and
# self-contained. The CLI commands dispatch to the right one via get_runtime().


@dataclass
class RuntimeInfo:
    """One-line description of the active runtime — used by `atlas status`."""
    mode: RuntimeMode
    label: str        # "systemd" / "systemd-user" / "tmux" / "nohup" / "manual"
    session: str      # systemd unit / tmux session name / "atlas2-proxy"
    pid: int | None
    extra: dict = field(default_factory=dict)


@dataclass
class ServiceSpec:
    """One supervised service: everything a backend needs, nothing proxy-specific.

    The proxy is one instance (see proxy_service_spec); llama-server is
    another. Legacy proxy names (tmux session "atlas", launchd label,
    Windows task) live on the proxy spec explicitly so generalising the
    backends changes no proxy behaviour.
    """
    name: str
    argv: tuple[str, ...]
    cwd: Path
    env: dict = field(default_factory=dict)
    pid_file: Path | None = None
    log_file: Path | None = None
    health_url: str | None = None
    description: str = ""
    session_name: str = ""      # tmux session (default: name)
    unit_name: str = ""         # systemd unit (default: f"{name}.service")
    launchd_label: str = ""     # default: f"com.atlas.{name}"
    task_name: str = ""         # Windows scheduled task (default: name)
    identity_markers: tuple[str, ...] = ()
    env_file: Path | None = None        # systemd EnvironmentFile= (proxy only)
    env_file_port_key: str | None = None  # .env key injected at start (proxy LISTEN_PORT)
    choice_file: Path | None = None     # persisted runtime-choice JSON (default data/runtime.json)
    manual_hint: str = ""

    def __post_init__(self):
        self.argv = tuple(str(a) for a in self.argv)
        self.cwd = Path(self.cwd)
        if not self.description: self.description = self.name
        if not self.session_name: self.session_name = self.name
        if not self.unit_name: self.unit_name = f"{self.name}.service"
        if not self.launchd_label: self.launchd_label = f"com.atlas.{self.name}"
        if not self.task_name: self.task_name = self.name
        if not self.identity_markers and self.argv:
            self.identity_markers = (Path(self.argv[0]).name,)

    def resolved_env(self) -> dict:
        """Static env + dynamic .env port injection (proxy LISTEN_PORT)."""
        env = dict(self.env)
        if self.env_file_port_key:
            port = env_file_port(self.cwd, self.env_file_port_key)
            if port is not None:
                env[self.env_file_port_key] = str(port)
        return env


def proxy_service_spec(repo_root: Path, venv_py: Path, service_name: str,
                       pid_file: Path | None = None,
                       log_file: Path | None = None) -> ServiceSpec:
    """The proxy as a ServiceSpec — exact legacy names/paths/argv."""
    base = data_dir(repo_root)
    return ServiceSpec(
        name="atlas-proxy",
        argv=(str(venv_py), "-m", "proxy.main"),
        cwd=repo_root,
        pid_file=pid_file or base / "run.pid",
        log_file=log_file or base / "run.log",
        description="Atlas Proxy",
        session_name="atlas",
        unit_name=Path(service_name).name,
        launchd_label="com.atlas.proxy",
        task_name="Atlas Proxy",
        identity_markers=("proxy.main",),
        env_file=env_file_path(repo_root),
        env_file_port_key="LISTEN_PORT",
        manual_hint="Run the proxy manually:  cd <repo> && .venv/bin/python -m proxy.main",
    )


class Runtime(Protocol):
    """Common interface for all runtime implementations."""
    info: RuntimeInfo

    def start(self) -> tuple[bool, str]: ...
    def stop(self) -> tuple[bool, str]: ...
    def status(self) -> tuple[bool, str]: ...
    def logs(self, follow: bool = True) -> int: ...
    def env_summary(self) -> dict: ...
    def cleanup(self) -> None: ...


class TailLogsMixin:
    """Shared ``logs()`` for runtimes backed by a plain log file.

    Systemd (journal), systemd-user (journal) and tmux (pane capture)
    keep their own ``logs()``; this covers nohup/manual/launchd/windows
    which previously triplicated the same tail implementation.
    """

    log_file: Path

    def logs(self, follow: bool = True) -> int:
        if not self.log_file.exists():
            print(f"No log file yet: {self.log_file}", file=sys.stderr)
            return 1
        cmd = ["tail", "-n", "40"]
        if follow:
            cmd.append("-f")
        cmd.append(str(self.log_file))
        try:
            return subprocess.call(cmd)
        except FileNotFoundError:
            return 1


# ---------------------------------------------------------------------------
# Tiny helpers used by the wizard
# ---------------------------------------------------------------------------

CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _popen_detached(args, flags, **kw):
    """Spawn a detached process, breaking away from the caller job object when
    allowed (Task Scheduler, SSH and terminal wrappers kill job members when the
    job closes). Falls back to a plain detached spawn if the job forbids it."""
    try:
        return subprocess.Popen(args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        return subprocess.Popen(args, creationflags=flags, **kw)


def _tail_text(path: Path, n: int = 15) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"(could not read log: {exc})"
    return "\n".join(lines[-n:]) or "(log is empty)"


def shlex_quote(s: str) -> str:
    """Quote a string for safe inclusion in a shell command."""
    import shlex
    return shlex.quote(s)


# ---------------------------------------------------------------------------
# Pidfile identity (PID-reuse guard)
# ---------------------------------------------------------------------------
# A pidfile is a claim, not proof: after a crash/reboot the PID can be
# recycled by an unrelated process, and blindly SIGTERM/-taskkill-ing it
# kills the stranger. Every pidfile consumer must confirm the PID still
# looks like OUR process before signalling it. The check is best-effort
# and platform-shaped (no psutil dependency is introduced for this).

def _argv_matches_markers(argv: list[str], markers: tuple[str, ...]) -> bool:
    """Anchored argv match: python executable + discrete -m <marker> token.

    Substring matching the raw command line lets ``proxy.main.py``,
    ``myproxy.main`` or ``--label=proxy.main`` pass. Instead require:
    argv[0] looks like a python interpreter, and some argv token is
    exactly ``-m`` followed by a marker (or ``<marker>.main``), or a
    token that IS the marker/module path as a whole token.
    """
    if not argv:
        return False
    exe = Path(argv[0]).name.lower()
    # Non-python service (llama-server): exe basename is the marker
    # (allow .exe suffix), optionally with a distinguishing arg token.
    for m in markers:
        ml = m.lower()
        # Generic interpreters/shells are never identity proof on their
        # own (any python process would match marker "python").
        if ml in ("python", "python3", "node", "bash", "sh", "zsh", "cmd"):
            continue
        if exe == ml or exe == ml + ".exe":
            return True
    if "python" not in exe:
        return False
    wanted = set()
    for m in markers:
        wanted.add(m)
        if not m.endswith(".main"):
            wanted.add(f"{m}.main")
    for i, tok in enumerate(argv[1:], start=1):
        low = tok.lower()
        if low in wanted:
            return True
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1].lower() in wanted:
            return True
        # Module invoked by path: .../proxy/main.py / .../dashboard/api/main.py
        if low.endswith("/main.py") or low.endswith("\\main.py"):
            for m in markers:
                root = m.rsplit(".main", 1)[0]
                if root.replace(".", "/") in low or root.replace(".", "\\") in low:
                    return True
    return False


def _powershell_path() -> str | None:
    """Absolute trusted PowerShell path (never cwd/PATH-resolved bare name
    for a privileged helper invocation — binary planting via PATH/cwd)."""
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT")
    candidates: list[str] = []
    if system_root:
        candidates.append(str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"))
    candidates.extend([
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    ])
    for c in candidates:
        if Path(c).is_file():
            return c
    return shutil.which("powershell") or shutil.which("pwsh")


def pid_identity_ok(pid: int, markers: tuple[str, ...] = ("proxy.main", "dashboard.api")) -> bool:
    """True when ``pid``'s command line looks like an Atlas process.

    Reads /proc/<pid>/cmdline on POSIX. On platforms without /proc
    (Windows, macOS without procfs) falls back to a liveness check via
    ``tasklist``/``ps`` output shape. Semantics are deliberately
    three-valued internally but boolean at this boundary:

    * cmdline READABLE and foreign  -> False (refuse to signal)
    * cmdline READABLE and ours     -> True
    * cmdline UNREADABLE (no procfs, ps/tasklist failed, process owned
      by another user so /proc is restricted) -> fall back to liveness
      ONLY when the caller opted in via ``allow_unverifiable``; the
      default stays fail-closed for signal decisions.

    Test doubles spawn fake PIDs with no real process; tests patch
    ``pid_is_ours``/``pid_identity_ok`` rather than this function
    pretending a nonexistent PID is ours.
    """
    return _pid_identity_state(pid, markers) is True


def _pid_identity_state(pid: int, markers: tuple[str, ...]) -> bool | None:
    """True=ours, False=provably foreign/dead, None=unknowable here."""
    if pid <= 0:
        return False
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        if proc_cmdline.exists():
            parts = proc_cmdline.read_bytes().split(b"\x00")
            argv = [p.decode("utf-8", "replace") for p in parts if p]
            if not argv:
                return None  # zombie/kernel thread: unknowable
            return _argv_matches_markers(argv, markers)
    except OSError:
        return None  # restricted /proc (other user's process)
    # No procfs (Windows/macOS): ask the OS what the process is.
    if os.name == "nt":
        # Query the real command line via CIM and require an ANCHORED
        # argv match (python exe + discrete -m <marker> token).
        # Unverifiable (no CIM access, parse failure) -> None
        # (fail-closed for signal decisions), never a bare image-name pass.
        ps = _powershell_path()
        if not ps:
            return None
        r = _run_quiet(
            [ps, "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine"],
            timeout=10.0)
        if r is None or r.returncode != 0:
            return None
        cmdline = (r.stdout or "").strip()
        if not cmdline:
            # No such process (CIM returns empty) or no access.
            return None
        import shlex as _shlex
        try:
            argv_nt = _shlex.split(cmdline, posix=False)
        except ValueError:
            argv_nt = cmdline.split()
        argv_clean = [a.strip('"') for a in argv_nt]
        return _argv_matches_markers(argv_clean, markers)
    r = _run_quiet(["ps", "-o", "command=", "-p", str(pid)], timeout=5.0)
    if r is None or r.returncode != 0:
        return None
    out = r.stdout or ""
    if not out.strip():
        return False
    import shlex as _shlex
    try:
        argv_ps = _shlex.split(out.strip())
    except ValueError:
        argv_ps = out.split()
    return _argv_matches_markers(argv_ps, markers)


def pid_is_ours(pid: int, *, allow_unverifiable: bool = False,
                markers: tuple[str, ...] = ("proxy.main", "dashboard.api")) -> bool:
    """Liveness + identity: True only for a live process that is ours.

    ``allow_unverifiable=True`` is for STATUS reporting only (a process
    we cannot introspect but can prove alive may be reported as
    "possibly running" by callers that distinguish the states); signal
    paths must keep the default False so an unverifiable PID is never
    a kill target.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but not signalable by us — identity unknowable here.
        return allow_unverifiable
    except OSError:
        return False
    state = _pid_identity_state(pid, markers)
    if state is None:
        return allow_unverifiable
    return state
