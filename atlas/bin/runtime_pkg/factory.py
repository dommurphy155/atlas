"""Runtime factory: persistence, candidate detection, install-with-fallback, get/build."""

from __future__ import annotations

import json
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .base import *
from .base import ServiceSpec, _run_quiet, proxy_service_spec
from .launchd import LaunchdRuntime
from .manual import ManualRuntime
from .nohup import NohupRuntime
from .systemd import SystemdRuntime, SystemdUserRuntime, _system_systemd_allowed
from .tmux import TmuxRuntime
from .windows import WindowsRuntime

# ---------------------------------------------------------------------------
# Persistence: data/runtime.json
# ---------------------------------------------------------------------------

RUNTIME_FILE_NAME = "runtime.json"


def _runtime_path(repo_root: Path) -> Path:
    return data_dir(repo_root) / RUNTIME_FILE_NAME


def load_runtime_choice(repo_root: Path, spec: ServiceSpec | None = None) -> dict | None:
    """Read the previously chosen runtime — None if not yet installed."""
    p = spec.choice_file if spec is not None and spec.choice_file else _runtime_path(repo_root)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def save_runtime_choice(repo_root: Path, env: RuntimeEnv, mode: RuntimeMode,
                        info: dict, spec: ServiceSpec | None = None) -> None:
    """Persist the install-time choice for subsequent commands."""
    p = spec.choice_file if spec is not None and spec.choice_file else _runtime_path(repo_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mode": mode,
        "env": asdict(env),
        "info": info,
        "installed_at": int(time.time()),
    }
    p.write_text(json.dumps(payload, indent=2))


# ---------------------------------------------------------------------------

def _runtime_paths(repo_root: Path, venv_py: Path):
    """Compute per-runtime paths (pidfile, log file) — kept centralised."""
    base = data_dir(repo_root)
    return {
        "pid_file": base / "run.pid",
        "log_file": base / "run.log",
        "venv_py": venv_py,
        "repo_root": repo_root,
    }


def _build(mode, env, repo_root, venv_py, service_name, spec):
    # build_runtime handles spec=None (proxy) and caller specs alike.
    # (Audit fix: this previously recursed into itself when spec was set,
    # so every managed-service start/stop/status hit RecursionError.)
    if spec is None:
        return build_runtime(mode, env, repo_root, venv_py, service_name)
    return build_runtime(mode, env, repo_root, venv_py, service_name,
                         spec=spec)


def install_runtime(repo_root: Path, venv_py: Path,
                   service_name: str,
                   spec: ServiceSpec | None = None) -> tuple[RuntimeMode, bool, str]:
    """Detect, attempt, verify, fallback. Only persist a runtime after a
    successful health check.

    The flow is:
      1. Detect the environment.
      2. Build an ordered list of runtime candidates.
      3. For each candidate: install (or start), then poll the proxy's
         health endpoint with a short bounded budget.
      4. If health succeeds: persist the choice and return.
      5. If health fails: cleanup the candidate and try the next.
      6. If every candidate fails: persist ``manual`` and return success
         so the installer itself never fails on a runtime problem.
    """
    env = detect_env()
    candidates = _candidate_modes(env)

    def _emit(msg: str) -> None:
        # Progress lines are consumed by the shell installer (which indents
        # them) and shown raw when invoked from the Python wizard.
        print(msg, flush=True)

    # NOTE: the "Detecting runtime — candidates: ..." line is intentionally
    # not emitted. It is internal detail the installer user does not need; the
    # selected runtime is still reported on the next line. Detection itself is
    # unchanged.

    last_message = "no runtime candidates available"
    first = True
    for mode in candidates:
        if first:
            _emit(f"Runtime: {mode}")
            first = False
        else:
            _emit(f"Falling back: {mode}")
        runtime = _build(mode, env, repo_root, venv_py, service_name, spec)
        installer = getattr(runtime, "install", None)
        try:
            ok, message = installer() if callable(installer) else runtime.start()
        except Exception as exc:  # installer crashed — treat as failure
            ok, message = False, f"{type(exc).__name__}: {exc}"

        if not ok:
            _emit(f"  ! {mode} failed: {message}")
            # Best-effort cleanup before falling back. Never raises.
            try:
                runtime.cleanup()
            except Exception:
                pass
            last_message = f"{mode}: {message}"
            continue

        # Install/start succeeded — now verify the proxy is actually healthy.
        healthy, health_msg = check_health(
            timeout_s=(30.0 if env.os == "windows" else HEALTH_TIMEOUT_S),
            url=spec.health_url if spec is not None else None,
            repo_root=repo_root,
        )
        if not healthy:
            _emit(f"  ! {mode} unhealthy: {health_msg}")
            try:
                runtime.cleanup()
            except Exception:
                pass
            last_message = f"{mode}: {health_msg}"
            continue

        _emit(f"  ✓ {mode} healthy: {health_msg}")
        save_runtime_choice(
            repo_root, env, mode, runtime.info.__dict__, spec=spec,
        )
        return mode, True, health_msg or message

    # Windows has one direct-process runtime; do not report success if it failed.
    if env.os == "windows":
        _emit(f"! Windows {spec.name if spec else 'proxy'} startup failed: {last_message}")
        return "scheduled-task", False, last_message

    # Everything failed — record manual so the installer still completes.
    _emit("! No automatic runtime manager available")
    manual_rt = _build("manual", env, repo_root, venv_py, service_name, spec)
    save_runtime_choice(
        repo_root, env, "manual", manual_rt.info.__dict__, spec=spec,
    )
    return "manual", True, (
        f"no runtime worked ({last_message}); persisted manual mode"
    )


# Health endpoint + bounded polling window. A few seconds is plenty for
# uvicorn to bind; we don't want the installer sitting around for minutes.
#
# NOTE: the fork's default LISTEN_PORT is 8000 (prod lives on 8000).
# We prefer reading it from proxy.config so we always check the right port;
# a hard-coded constant is only used as a last-resort fallback.
HEALTH_PORT_DEFAULT = 8788  # proxy.config LISTEN_PORT default
HEALTH_TIMEOUT_S = 6.0
HEALTH_POLL_S = 0.25


def _health_url(repo_root: Path) -> str:
    """Resolve the actual proxy port for this repo.

    Priority:
      1. ``.env`` LISTEN_PORT — the user's persisted selection, which every
         launcher injects. This used to be skipped entirely, so a custom
         port was health-checked on 8788 and the installer reported a
         healthy custom-port proxy as failed (and vice versa).
      2. ``data/bound_port`` — written by the running proxy with the port
         it actually bound to. Only consulted when .env has no opinion:
         it is a leftover from a previous run and outranking .env made a
         stale 8788 shadow a newly selected 9000 indefinitely.
      3. env / ``proxy.config.LISTEN_PORT``.
      4. The compiled-in default.
    """
    from .base import data_dir as _base_data_dir
    from .base import env_file_port
    port = env_file_port(repo_root, "LISTEN_PORT")
    if port is None:
        bp = _base_data_dir(repo_root) / "bound_port"
        if bp.exists():
            try:
                v = int(bp.read_text().strip())
                if 1 <= v <= 65535:
                    port = v
            except (ValueError, OSError):
                pass
    if port is None:
        try:
            sys.path.insert(0, str(repo_root))
            from proxy.config import LISTEN_PORT  # type: ignore
            port = int(LISTEN_PORT)
        except Exception:
            pass
    if port is None:
        port = HEALTH_PORT_DEFAULT
    return f"http://127.0.0.1:{port}/health"


def check_health(timeout_s: float = HEALTH_TIMEOUT_S,
                 url: str | None = None,
                 repo_root: Path | None = None) -> tuple[bool, str]:
    """Poll the proxy health endpoint with a short bounded budget.

    Returns (True, "ok") on success or (False, reason) on timeout/error.
    Uses urllib so we don't pull requests into the installer path.
    """
    import urllib.error
    import urllib.request

    if url is None:
        if repo_root is None:
            url = f"http://127.0.0.1:{HEALTH_PORT_DEFAULT}/health"
        else:
            url = _health_url(repo_root)

    deadline = time.monotonic() + timeout_s
    last_err = ""
    # Loopback must never go through a system/VPN proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=0.5) as resp:
                if 200 <= resp.status < 300:
                    return True, f"health check passed ({url})"
                last_err = f"status {resp.status}"
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            last_err = getattr(exc, "reason", None) or str(exc) or "unreachable"
        except TimeoutError:
            last_err = "timeout"
        time.sleep(HEALTH_POLL_S)
    return False, f"health check failed: {last_err or 'no response'} ({url})"


def _candidate_modes(env: RuntimeEnv) -> list[RuntimeMode]:
    """Build the ordered list of runtime candidates for this environment.

    Linux:  systemd-user -> tmux -> nohup
    macOS:  launchd -> tmux -> nohup
    Windows: detached process -> manual
    Other:  tmux -> nohup
    Manual is always the final fallback (handled by the caller).
    """
    if env.os == "linux":
        candidates: list[RuntimeMode] = []
        if env.systemd_user_usable:
            candidates.append("systemd-user")
        if env.tmux_usable:
            candidates.append("tmux")
        if env.nohup_usable:
            candidates.append("nohup")
        return candidates
    if env.os == "macos":
        candidates = []
        if env.launchd_usable:
            candidates.append("launchd")
        if env.tmux_usable:
            candidates.append("tmux")
        if env.nohup_usable:
            candidates.append("nohup")
        return candidates
    if env.os == "windows":
        return ["scheduled-task"]
    candidates = []
    if env.tmux_usable:
        candidates.append("tmux")
    if env.nohup_usable:
        candidates.append("nohup")
    return candidates


def build_runtime(mode: RuntimeMode, env: RuntimeEnv, repo_root: Path,
                  venv_py: Path, service_name: str,
                  spec: ServiceSpec | None = None) -> Runtime:
    """Construct the Runtime implementation for the chosen mode.

    spec=None builds the proxy spec (legacy behaviour, byte-identical
    names/paths); a caller-supplied spec supervises another service
    (e.g. llama-server) through the same backends.
    """
    paths = _runtime_paths(repo_root, venv_py)
    if spec is None:
        spec = proxy_service_spec(repo_root, venv_py, service_name,
                                  pid_file=paths["pid_file"],
                                  log_file=paths["log_file"])
    if mode == "systemd":
        return SystemdRuntime(env, repo_root, service_name, paths["venv_py"], spec=spec)
    if mode == "systemd-user":
        return SystemdUserRuntime(env, repo_root, service_name, paths["venv_py"], spec=spec)
    if mode == "tmux":
        tmux_bin = env.tmux_bin or shutil.which("tmux") or "tmux"
        return TmuxRuntime(env, repo_root, tmux_bin, paths["venv_py"],
                           paths["log_file"], spec=spec)
    if mode == "nohup":
        return NohupRuntime(env, repo_root, paths["venv_py"],
                            paths["pid_file"], paths["log_file"], spec=spec)
    if mode == "manual":
        return ManualRuntime(spec=spec if spec.env_file is None else None)
    if mode == "launchd":
        return LaunchdRuntime(env, repo_root, service_name,
                              paths["venv_py"], paths["log_file"], spec=spec)
    if mode == "scheduled-task":
        return WindowsRuntime(env, repo_root, service_name,
                              paths["venv_py"], paths["log_file"], spec=spec)
    raise ValueError(f"unknown runtime mode: {mode!r}")


def get_runtime(repo_root: Path, venv_py: Path, service_name: str,
                spec: ServiceSpec | None = None) -> Runtime:
    """Pick the active Runtime for subsequent commands.

    Strategy:
      1. If `data/runtime.json` exists AND the persisted mode is still
         actually usable on this host, honour it.
      2. Otherwise re-detect from the environment and pick the best
         available mode (with ``manual`` as the last-resort fallback).

    This is intentionally forgiving: a host that previously had
    systemd-user but lost its user-bus between installs will not get
    stuck trying to use a runtime that no longer exists.
    """
    persisted = load_runtime_choice(repo_root, spec=spec)
    env = detect_env()

    # Windows: the scheduled-task runtime is the only candidate. Honour
    # a persisted choice when present (previously written on install but
    # never read back — install_runtime persists it via save_runtime_choice).
    if env.os == "windows":
        return _build("scheduled-task", env, repo_root, venv_py, service_name, spec)

    if persisted:
        mode = persisted.get("mode", "nohup")
        if _mode_usable(mode, env, spec.unit_name if spec else service_name):
            return _build(mode, env, repo_root, venv_py, service_name, spec)

    # Re-detect from the live environment. System systemd is deliberately
    # absent here: without an explicit persisted opt-in this install keeps
    # the shared default (systemd --user -> tmux -> nohup).
    candidates = _candidate_modes(env)
    for mode in candidates:
        if _mode_usable(mode, env, spec.unit_name if spec else service_name):
            return _build(mode, env, repo_root, venv_py, service_name, spec)

    return _build("manual", env, repo_root, venv_py, service_name, spec)


def _systemd_system_installed(service_name: str) -> bool:
    """True if a system unit for *service_name* is already installed locally.

    Read-only probe used solely to validate an explicit persisted
    ``"systemd"`` opt-in — it never selects systemd on its own. Any
    unexpected failure means "not usable" so we fall back to the
    auto-detected runtime instead of half-driving a missing unit.
    """
    try:
        unit = Path("/etc/systemd/system") / Path(service_name).name
        if not unit.is_file():
            return False
        r = _run_quiet(["systemctl", "cat", Path(service_name).name], timeout=5.0)
        return r is not None and r.returncode == 0
    except Exception:
        return False


def _mode_usable(mode: RuntimeMode, env: RuntimeEnv, service_name: str | None = None) -> bool:
    """Is this mode actually usable on the current host right now?"""
    if mode == "systemd":
        # System systemd is opt-in only: reachable solely via a persisted
        # "systemd" choice in data/runtime.json (get_runtime step 1) AND
        # the operator environment opt-in (ATLAS_ALLOW_SYSTEM_SYSTEMD=1).
        # The JSON string alone never authorises sudo systemctl — anyone
        # who can write data/runtime.json must not be able to escalate.
        # Auto-detection (_candidate_modes) never offers it,
        # so default installs keep the tmux/systemd --user behaviour.
        # Requires: Linux + systemd PID 1 + systemctl + the unit already
        # installed on this host. Root drives it without sudo; a non-root
        # user relies on the existing _sudo_prefix() in SystemdRuntime.
        if service_name is None:
            return False
        return (
            _system_systemd_allowed(env)
            and env.os == "linux"
            and env.has_systemctl
            and env.systemd_pid1
            and _systemd_system_installed(service_name)
        )
    if mode == "systemd-user":
        return env.systemd_user_usable
    if mode == "tmux":
        return env.tmux_usable
    if mode == "nohup":
        return env.nohup_usable
    if mode == "launchd":
        return env.launchd_usable
    if mode == "scheduled-task":
        return env.os == "windows"
    if mode == "manual":
        return True
    return False


