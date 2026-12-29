"""Dashboard setup: create the admin, then start the dashboard.

Cross-platform by construction — no systemd, no shell, no ``&``. The dashboard
is launched as a detached child of this process (Windows: new process group;
POSIX: new session) and then polled over loopback HTTP until it answers.

Passwords are read visibly by the wizard (wizard._prompt_password — the
user must see what they type) and are handed to the setup child
on stdin, never as an argv element: argv is world-readable via ``ps``
and ``/proc/<pid>/cmdline``, while stdin is not.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DASHBOARD_LOG = "dashboard.log"
DASHBOARD_PID = "dashboard.pid"


def _data_dir(repo: Path) -> Path:
    """Canonical user-data dir (npm: ATLAS_DATA_DIR, else <repo>/data).

    Previously pid/log were hardcoded to <repo>/data/... which on npm
    installs wrote into the IMMUTABLE install tree and disagreed with
    atlas/bin/dashboard_cli._data_dir() (ATLAS_DATA_DIR-aware) — the CLI
    then looked for the pidfile in ~/.atlas/data and never found the
    one the wizard wrote. One resolver everywhere (setup.core.data_dir).
    """
    from setup.core import data_dir as _core_data_dir
    return _core_data_dir(repo)

# Loopback must never go through a system or VPN proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------------------
# Paths / config
# ---------------------------------------------------------------------------
def dashboard_pid_file(repo: Path) -> Path:
    return _data_dir(repo) / DASHBOARD_PID


def dashboard_log_file(repo: Path) -> Path:
    return _data_dir(repo) / DASHBOARD_LOG


def dashboard_config(repo: Path, venv_py: Path) -> dict:
    """Read the dashboard's effective host/port without importing the app."""
    # Read from the resolved .env first (same file the running service
    # reads: ATLAS_ENV_FILE > ATLAS_DATA_DIR/.env > <repo>/.env), via
    # setup.core.dashboard_port so the "8080" default lives in exactly
    # one place. The resolved value is then exported so the app import
    # below (which now also reads .env) agrees with it.
    from setup.core import dashboard_port as _resolved_dash_port
    dash_port = str(_resolved_dash_port(repo))
    os.environ["DASHBOARD_PORT"] = dash_port

    sys.path.insert(0, str(repo))
    try:
        from dashboard.api.config import APP_HOST, APP_PORT  # type: ignore
        return {"host": APP_HOST, "port": int(APP_PORT)}
    except Exception:
        return {"host": "127.0.0.1", "port": int(dash_port)}
    finally:
        try:
            sys.path.remove(str(repo))
        except ValueError:
            pass


def _base_url(cfg: dict) -> str:
    host = cfg["host"]
    # A wildcard bind is not a connectable address.
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{cfg['port']}"


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
def health_check(repo: Path, timeout: float = 20.0) -> tuple[bool, str]:
    """Bounded poll of the dashboard /api/health endpoint."""
    cfg = dashboard_config(repo, Path(sys.executable))
    url = f"{_base_url(cfg)}/api/health"
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            with _OPENER.open(url, timeout=1.5) as r:
                if 200 <= r.status < 300:
                    return True, f"healthy ({r.status}) @ {url}"
                last = f"status {r.status}"
        except urllib.error.HTTPError as e:
            last = f"http {e.code}"
        except (urllib.error.URLError, ConnectionError, OSError):
            last = "unreachable"
        time.sleep(0.4)
    return False, f"unhealthy: {last} ({url})"


def port_in_use(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Admin creation
# ---------------------------------------------------------------------------
def _create_admin(repo: Path, venv_py: Path, password: str,
                  username: str = "admin", email: str = "") -> tuple[bool, str]:
    """Create the admin row. Returns (ok, message).

    Runs in a subprocess so a failure can never take the installer down, and so
    the dashboard package is imported against the venv's dependencies.
    """
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(repo)!r})\n"
        "from dashboard.api import db, security\n"
        "db.init_db()\n"
        "pw = sys.stdin.readline().rstrip('\\n')\n"
        f"ok, msg = security.create_admin({username!r}, pw, email={email!r})\n"
        "print('OK' if ok else 'ERR:' + msg)\n"
    )
    try:
        p = subprocess.run(
            [str(venv_py), "-c", code],
            input=password + "\n",
            capture_output=True, text=True, timeout=120, cwd=str(repo),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"could not run setup: {e}"
    out = (p.stdout or "").strip().splitlines()
    last = out[-1] if out else ""
    if p.returncode == 0 and last == "OK":
        return True, "admin created"
    if last.startswith("ERR:"):
        return False, last[4:]
    return False, (p.stderr or p.stdout or "unknown error").strip()[-300:]


def ensure_admin(repo: Path, venv_py: Path, prompt_fn) -> tuple[bool, str]:
    """The ONE wizard admin-creation path. Returns (ok, message).

    ``prompt_fn(label) -> str`` reads a password line (dependency-injected
    so tests drive it without a TTY). Behaviour:
      * admin already exists -> keep it, (True, "already exists")
      * prompt -> confirm -> strength check -> create via subprocess
    Passwords are read visibly (wizard._prompt_password). The value
    travels on stdin to the child, never argv.
    """
    if admin_exists(repo, venv_py):
        return True, "already exists"
    username = (prompt_fn("Username [admin]: ") or "").strip() or "admin"
    email = (prompt_fn("Email (for sign-in, optional): ") or "").strip().lower()
    if email and "@" not in email:
        return False, "that email does not look right"
    pw1 = prompt_fn("Set dashboard password: ")
    if not pw1:
        return False, "no password entered"
    pw2 = prompt_fn("Confirm password: ")
    if pw1 != pw2:
        return False, "passwords did not match"
    # Strength check in-process when possible; the subprocess create is
    # the authority either way (create_admin re-checks nothing about
    # strength, so a permissive fallback here only accepts, never
    # silently rejects a password the server would accept).
    try:
        sys.path.insert(0, str(repo))
        from dashboard.api.security import password_strength_ok  # type: ignore
        ok, msg = password_strength_ok(pw1)
    except Exception:
        ok, msg = True, "ok"
    finally:
        try:
            sys.path.remove(str(repo))
        except ValueError:
            pass
    if not ok:
        return False, msg
    return _create_admin(repo, venv_py, pw1, username, email)


def admin_exists(repo: Path, venv_py: Path) -> bool:
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(repo)!r})\n"
        "from dashboard.api import db, security\n"
        "db.init_db()\n"
        "print('YES' if security.admin_exists() else 'NO')\n"
    )
    try:
        p = subprocess.run(
            [str(venv_py), "-c", code],
            capture_output=True, text=True, timeout=60, cwd=str(repo),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "YES" in (p.stdout or "")


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
def _already_running(repo: Path) -> bool:
    pidf = dashboard_pid_file(repo)
    if pidf.exists():
        try:
            pid = int(pidf.read_text().strip())
        except (OSError, ValueError):
            pidf.unlink(missing_ok=True)
            return False
        # PID-reuse guard: liveness alone is not proof it is the
        # dashboard (mirrors dashboard_cli._dashboard_pid).
        try:
            sys.path.insert(0, str(repo / "atlas" / "bin"))
            from runtime_pkg.base import _pid_identity_state
            state = _pid_identity_state(pid, ("dashboard.api",))
        except Exception:
            state = None
        if state is False:
            pidf.unlink(missing_ok=True)
            return False
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            pidf.unlink(missing_ok=True)
    return False


def _ensure_frontend_built(repo: Path) -> None:
    """Build the dashboard SPA (dist/) if it is missing.

    dist/ is gitignored and not shipped in the npm bundle, so a fresh install
    has no frontend — the dashboard starts but '/' 404s. Build it once here so
    the UI is actually served. Best-effort: never fails the install.
    """
    web = repo / "dashboard" / "web"
    dist = web / "dist"
    if (dist / "index.html").is_file():
        return
    if not (web / "package.json").is_file():
        return
    # Prefer bun (fast, present on most dev boxes), then npm.
    import shutil as _sh
    if _sh.which("bun"):
        install = ["bun", "install"]
        runner = ["bun", "run", "build"]
    elif _sh.which("npm"):
        install = ["npm", "install"]
        runner = ["npm", "run", "build"]
    else:
        return
    try:
        # A fresh checkout has no node_modules — install before building.
        if not (web / "node_modules").is_dir():
            subprocess.run(install, cwd=str(web), capture_output=True, text=True,
                           timeout=600, check=False)
        subprocess.run(runner, cwd=str(web), capture_output=True, text=True,
                       timeout=600, check=False)
    except Exception:
        pass  # best-effort; the dashboard still serves /api/health


def launch_detached(argv: list[str], *, cwd: str, log_file: Path):
    """Launch a long-lived child detached, appending to ``log_file``.

    The ONE detached-launch implementation for the installer layer
    (dashboard now; proxy fallback historically duplicated it inline).
    Windows: new process group. POSIX: new session, so the child
    survives the installer/console exiting. The log handle is pinned on
    the Popen object so output survives external log rotation for the
    child's lifetime. Supervision note: this is a *detached session*
    launch, not a supervised unit — on systemd installs the dashboard
    unit (dashboard/deploy/atlas-dashboard.service) is the supervised
    path; the wizard prints which mode it used so the asymmetry with
    the proxy's supervisor is never silent.
    """
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_file, "ab")
    try:
        if os.name == "nt":
            proc = subprocess.Popen(
                argv, stdout=log_fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, cwd=cwd,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        else:
            proc = subprocess.Popen(
                argv, stdout=log_fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, cwd=cwd,
                start_new_session=True,
            )
    except (FileNotFoundError, OSError):
        log_fh.close()
        raise
    proc._log_fh = log_fh  # type: ignore[attr-defined]
    return proc


def start_detached(repo: Path, venv_py: Path) -> tuple[bool, str, int | None]:
    """Launch dashboard.api.main detached. Returns (ok, message, pid)."""
    if _already_running(repo):
        return True, "dashboard already running", None

    _ensure_frontend_built(repo)

    cfg = dashboard_config(repo, venv_py)
    if port_in_use("127.0.0.1", cfg["port"]):
        ok, msg = health_check(repo, timeout=2.0)
        if ok:
            return True, f"dashboard already serving on port {cfg['port']}", None
        return False, (f"port {cfg['port']} is in use but the dashboard is not "
                       f"healthy: {msg}. Free the port and retry."), None

    log = dashboard_log_file(repo)
    try:
        proc = launch_detached(
            [str(venv_py), "-m", "dashboard.api.main"],
            cwd=str(repo), log_file=log,
        )
    except (FileNotFoundError, OSError) as e:
        return False, f"could not start dashboard: {e}", None

    try:
        dashboard_pid_file(repo).parent.mkdir(parents=True, exist_ok=True)
        dashboard_pid_file(repo).write_text(str(proc.pid))
    except OSError:
        pass

    return True, f"dashboard starting (pid={proc.pid}, log={log})", proc.pid