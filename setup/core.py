"""Cross-platform core for the simplified Atlas installer.

Pure-stdlib. Handles OS detection, venv management, dependency installation,
OpenRouter key storage, proxy startup (detached), and health verification.

Setup flow (one command):
    1. Bootstrap   — detect OS, check Python >= 3.10, create venv, install deps
    2. Collect keys — prompt for OpenRouter API key(s), save to key file
    3. Start proxy — launch proxy.main detached, verify /health + keys loaded
    4. Exit        — report success, tell user how to stop

Harness configuration, supervisor auto-start and CLI shims are
all offered by the wizard (see setup/wizard.py) — this module is the
shared core they build on.
Cross-platform: Linux, macOS, Windows.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
KEY_FILE_NAME = "data/openrouter_data/openroute_keys.txt"
RUNTIME_PROVIDER_FILE = "data/proxy_data/runtime_provider.json"
DEFAULT_PORT = 8788  # proxy.config.LISTEN_PORT default
HEALTH_PATH = "/health"

SERVICE_NAME = "atlas-proxy.service"
"""systemd unit / launchd job / scheduled-task name. Shared across backends."""


# ---------------------------------------------------------------------------
# OS detection
# ---------------------------------------------------------------------------
def detect_os() -> str:
    """Return 'linux', 'macos', 'windows', or the raw platform name."""
    sysname = platform.system().lower()
    if sysname == "linux":
        return "linux"
    if sysname == "darwin":
        return "macos"
    if sysname in ("windows", "win32"):
        return "windows"
    return sysname


def is_windows() -> bool:
    return detect_os() == "windows"


def data_dir(repo: Path) -> Path:
    """Data directory for user state.

    The npm distribution keeps data outside the immutable install tree and
    passes ATLAS_DATA_DIR in; a GitHub install leaves it unset and uses the
    in-repo data/ directory.
    """
    override = os.environ.get("ATLAS_DATA_DIR")
    return Path(override) if override else repo / "data"


def env_file(repo: Path) -> Path:
    """The .env every Atlas process reads/writes (single source of truth).

    Priority mirrors ``atlas/bin/runtime.env_file_path`` — the installer
    cannot import that module without depending on the installed tree, so
    the rule is duplicated deliberately and pinned by tests:

    1. ``ATLAS_ENV_FILE`` (npm shim)
    2. ``ATLAS_DATA_DIR/.env``
    3. ``<repo>/.env`` (GitHub installs)

    Previously setup hardcoded ``<repo>/.env`` while the dashboard read
    ``ATLAS_ENV_FILE``, splitting configuration truth on npm installs.
    """
    explicit = os.environ.get("ATLAS_ENV_FILE")
    if explicit:
        return Path(explicit)
    if os.environ.get("ATLAS_DATA_DIR"):
        return data_dir(repo) / ".env"
    return repo / ".env"


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def repo_root() -> Path:
    """Repository root = parent of the setup/ package dir."""
    return Path(__file__).resolve().parent.parent


def venv_dir(repo: Path) -> Path:
    return repo / ".venv"


def venv_python(repo: Path) -> Path:
    """Path to the venv's python executable (OS-aware)."""
    base = venv_dir(repo)
    if is_windows():
        return base / "Scripts" / "python.exe"
    return base / "bin" / "python"


def venv_python_exists(repo: Path) -> bool:
    return venv_python(repo).is_file()


def key_file(repo: Path) -> Path:
    return data_dir(repo) / "openrouter_data" / "openroute_keys.txt"


def runtime_provider_file(repo: Path) -> Path:
    return data_dir(repo) / "proxy_data" / "runtime_provider.json"


def log_file(repo: Path) -> Path:
    return data_dir(repo) / "run.log"


def pid_file(repo: Path) -> Path:
    return data_dir(repo) / "run.pid"


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
def ensure_data_dirs(repo: Path) -> None:
    """Create data subdirectories used by the proxy and installer."""
    base = data_dir(repo)
    (base / "openrouter_data").mkdir(parents=True, exist_ok=True)
    (base / "nvda_data").mkdir(parents=True, exist_ok=True)
    (base / "groq_data").mkdir(parents=True, exist_ok=True)
    (base / "dahl_data").mkdir(parents=True, exist_ok=True)
    (base / "inferaft_data").mkdir(parents=True, exist_ok=True)
    for _slug in PAID_PROVIDERS:
        (base / f"{_slug}_data").mkdir(parents=True, exist_ok=True)
    (base / "local_data").mkdir(parents=True, exist_ok=True)
    (base / "proxy_data").mkdir(parents=True, exist_ok=True)


def nv_key_file(repo: Path) -> Path:
    """NVIDIA key file (nvda_data/keys.txt) under the canonical data dir."""
    return data_dir(repo) / "nvda_data" / "keys.txt"


def groq_key_file(repo: Path) -> Path:
    """Groq key file (groq_data/keys.txt) under the canonical data dir."""
    return data_dir(repo) / "groq_data" / "keys.txt"


def dahl_key_file(repo: Path) -> Path:
    """Dahl key file (dahl_data/keys.txt) under the canonical data dir."""
    return data_dir(repo) / "dahl_data" / "keys.txt"


def inferaft_key_file(repo: Path) -> Path:
    """Inferaft key file (inferaft_data/keys.txt)."""
    return data_dir(repo) / "inferaft_data" / "keys.txt"


PAID_PROVIDERS = ("openai", "anthropic", "google", "xai", "deepseek", "zai",
                  "moonshot", "minimax", "alibaba", "mistral", "cohere")


def provider_key_file(repo: Path, provider: str) -> Path:
    """Key file for any provider slug (paid makers: <slug>_data/keys.txt)."""
    slug = {"gemini": "google", "kimi": "moonshot", "qwen": "alibaba"}.get(
        provider, provider)
    if slug == "openrouter":
        return key_file(repo)
    if slug == "nvidia":
        return nv_key_file(repo)
    return data_dir(repo) / f"{slug}_data" / "keys.txt"
def local_config_file(repo: Path) -> Path:
    """Local model settings (local_data/config.json)."""
    return data_dir(repo) / "local_data" / "config.json"


def create_venv(repo: Path, quiet: bool = True) -> bool:
    """Create repo/.venv (idempotent). Returns True on success."""
    if venv_python_exists(repo):
        return True
    try:
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir(repo))],
            capture_output=quiet, text=True, timeout=120,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        print(f"venv creation failed: {e}", file=sys.stderr)
        return False
    return venv_python_exists(repo)


def install_requirements(repo: Path, venv_py: Path, quiet: bool = True) -> bool:
    """pip install -r requirements.txt into the venv (idempotent)."""
    req = repo / "requirements.txt"
    if not req.exists():
        print(f"[!] requirements.txt not found at {req}", file=sys.stderr)
        return False
    req_args = ["-r", str(req)]
    log = repo / ".installer.log"
    base = ["-q"] if quiet else ["-v"]
    try:
        with open(log, "ab") as lf:
            r = subprocess.run(
                [str(venv_py), "-m", "pip", "install", *base, "--no-input",
                 *req_args],
                stdout=lf, stderr=subprocess.STDOUT, timeout=600,
            )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        print(f"pip install failed: {e} (log: {log})", file=sys.stderr)
        return False
    if r.returncode != 0:
        print(f"pip install failed (rc={r.returncode}); see {log}", file=sys.stderr)
        return False
    return True


def deps_importable(repo: Path, venv_py: Path) -> bool:
    """True if the venv can import the proxy runtime deps."""
    try:
        r = subprocess.run(
            [str(venv_py), "-c", "import fastapi, uvicorn, httpx, orjson, textual"],
            capture_output=True, text=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def bootstrap(repo: Path) -> Path:
    """Full bootstrap: data dirs → venv → deps. Returns the venv python path.

    Silent on success (the wizard owns the terminal); failures still raise
    so the caller can report them.
    """
    ensure_data_dirs(repo)
    if not venv_python_exists(repo):
        if not create_venv(repo):
            raise RuntimeError("failed to create virtualenv")
    if not deps_importable(repo, venv_python(repo)):
        if not install_requirements(repo, venv_python(repo)):
            raise RuntimeError("failed to install requirements")
    return venv_python(repo)


# ---------------------------------------------------------------------------
# OpenRouter keys
# ---------------------------------------------------------------------------
def read_keys(path: Path) -> list[str]:
    """Read existing keys from the key file (skips blanks and comments)."""
    if not path.exists():
        return []
    return [ln.strip() for ln in path.read_text().splitlines()
            if ln.strip() and not ln.startswith("#")]


def append_keys(path: Path, new_keys: list[str]) -> int:
    """Append de-duplicated keys to the key file. Returns count newly added.

    The file holds live API keys, so it is created 0600 and never left at the
    process umask default.
    """
    existing = set(read_keys(path))
    to_add = [k for k in new_keys if k not in existing]
    if not to_add:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = "" if (path.exists() and path.read_text().endswith("\n")) else "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(suffix + "\n".join(to_add) + "\n")
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return len(to_add)


KEY_PREFIXES = ("sk-", "sk-ant-", "sk-proj-", "sk-openai-", "nvapi-", "gsk_", "dahl_", "rl_", "xai-")
"""Accepted key prefixes, mirroring ``proxy.keypool._KEY_PREFIXES``.

Duplicated rather than imported: ``setup.core`` is stdlib-only and must run
before third-party deps (and therefore ``proxy.*``) are importable.  Keep the
two in sync — ``tests/test_windows_shim.py`` guards the ``sk-`` cases.
"""


def key_prefix_ok(key: str) -> bool:
    """Sanity check: does the key look like one the proxy can load?

    Mirrors ``proxy.keypool._KEY_PREFIXES`` — the loader that actually decides
    whether a key is usable.  It accepts any ``sk-`` key (OpenRouter's
    ``sk-or-``, plus ``sk-ant-``/``sk-proj-``/``sk-openai-``) and NVIDIA's
    ``nvapi-``, Groq's ``gsk_`` and Dahl's ``dahl_``.  Requiring ``sk-or-`` here warned on keys the proxy would
    happily load, so the check was a false negative rather than a safeguard.
    """
    return key.startswith(KEY_PREFIXES)


# ---------------------------------------------------------------------------
# OS-specific setup module
# ---------------------------------------------------------------------------
def _os_module():
    """Return the unified OS-install module (setup.osinstall).

    Re-exported here because the installers (install.ps1 -Check/-Uninstall,
    install.sh --check/--uninstall) call ``core._os_module()`` from an inline
    script.  ``setup.wizard`` delegates here too — single source of truth.
    (Formerly three per-OS shim modules differing only in shim kind.)
    """
    import importlib

    return importlib.import_module(".osinstall", package="setup")


def _detect_os_name() -> str:
    """Map the host to a setup-module suffix (linux/macos/windows)."""
    sysname = platform.system().lower()
    if sysname == "darwin":
        return "macos"
    if sysname in ("windows", "win32"):
        return "windows"
    if sysname == "linux":
        return "linux"
    # Unknown POSIX-ish host: linux is the closest safe default.
    return "linux"


def start_proxy(repo: Path) -> tuple[bool, str]:
    """Start the proxy via the OS supervisor (see setup._supervisor)."""
    from . import _supervisor

    return _supervisor.start_proxy(repo)


def verify_startup(repo: Path) -> tuple[bool, str]:
    """Report the active runtime's status (see setup._supervisor)."""
    from . import _supervisor

    return _supervisor.verify_startup(repo)


def uninstall_runtime(repo: Path) -> tuple[bool, str]:
    """Stop the proxy and remove its runtime config (see setup._supervisor)."""
    from . import _supervisor

    return _supervisor.uninstall_runtime(repo)


# ---------------------------------------------------------------------------
# Proxy config
# ---------------------------------------------------------------------------
PROXY_DEFAULT_PORT = 8788
DASHBOARD_DEFAULT_PORT = 8080


def _env_port(repo: Path, key: str) -> int | None:
    """Read KEY from the resolved .env (the authoritative port file)."""
    resolved_env = env_file(repo)
    if resolved_env.exists():
        for ln in resolved_env.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.strip().startswith(f"{key}="):
                v = ln.split("=", 1)[1].strip()
                if v.isdigit() and 1 <= int(v) <= 65535:
                    return int(v)
    return None


def proxy_port(repo: Path) -> int:
    """Resolve the port the proxy will bind to.

    Priority: .env LISTEN_PORT -> env LISTEN_PORT -> proxy.config.LISTEN_PORT
    -> 8788. .env is where ``atlas ports`` persists the user's selection and
    what every launcher injects, so it outranks an ambient shell variable.
    """
    dotenv_port = _env_port(repo, "LISTEN_PORT")
    if dotenv_port is not None:
        return dotenv_port
    envp = os.environ.get("LISTEN_PORT")
    if envp and envp.isdigit():
        return int(envp)
    sys.path.insert(0, str(repo))
    try:
        from proxy.config import LISTEN_PORT  # type: ignore
        return int(LISTEN_PORT)
    except Exception:
        return 8788


def health_url(repo: Path) -> str:
    return f"http://127.0.0.1:{proxy_port(repo)}{HEALTH_PATH}"


def write_runtime_provider(repo: Path, provider: str = "openrouter",
                           model: str = "") -> None:
    """Write data/proxy_data/runtime_provider.json for *provider*+*model*.

    Provider and model are always written together: the proxy resolves the
    runtime model scoped to the recorded provider, so a kilo selection
    carries its kilo model and an openrouter selection carries its model.

    """
    rp = runtime_provider_file(repo)
    rp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"provider": provider, "model": model, "timestamp": int(time.time())}
    rp.write_text(json.dumps(payload, indent=2))


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------
def health_check(repo: Path, timeout: float = 8.0) -> tuple[bool, str]:
    """Bounded poll of the proxy /health endpoint."""
    import urllib.error
    import urllib.request
    url = health_url(repo)
    deadline = time.monotonic() + timeout
    last = "no response"
    # Loopback must never go through a system/VPN proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as r:
                if 200 <= r.status < 300:
                    return True, f"healthy ({r.status}) @ {url}"
                last = f"status {r.status}"
        except urllib.error.HTTPError as e:
            last = f"http {e.code}"
        except (urllib.error.URLError, ConnectionError, OSError):
            last = "unreachable"
        time.sleep(0.3)
    return False, f"unhealthy: {last} ({url})"


def is_port_in_use(host: str, port: int, timeout: float = 1.0) -> bool:
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _can_bind(host: str, port: int) -> bool:
    """True if a TCP port can actually be bound (stronger than a connect probe)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def find_available_port(preferred: int, host: str = "127.0.0.1",
                        scan: int = 20) -> tuple[int, bool]:
    """Return (port, changed). Try *preferred* first (bind test), then scan up.

    A port is usable only if it can actually be bound — a connect probe alone
    misses sockets bound to a specific interface and races with other binders.
    """
    if _can_bind(host, preferred):
        return preferred, False
    for candidate in range(preferred + 1, preferred + 1 + scan):
        if _can_bind(host, candidate):
            return candidate, True
    return preferred, False  # give up; let the real bind surface the error


def write_env_port(repo: Path, key: str, value: int) -> None:
    """Set KEY=value in the resolved .env, preserving lines. Atomic."""
    resolved_env = env_file(repo)
    lines = []
    if resolved_env.exists():
        lines = resolved_env.read_text(encoding="utf-8").splitlines()
    out, found = [], False
    for ln in lines:
        if ln.strip().startswith(f"{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(ln)
    if not found:
        out.append(f"{key}={value}")
    # .env holds secrets — write the temp file 0600, no symlink following, and
    # re-assert the mode after the rename (mirrors append_keys()).
    resolved_env.parent.mkdir(parents=True, exist_ok=True)
    tmp = resolved_env.with_name(resolved_env.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, resolved_env)
    finally:
        try:
            os.chmod(resolved_env, 0o600)
        except OSError:
            pass


def validate_port(port: int) -> None:
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Port {port} is out of valid range (1-65535)")


def dashboard_port(repo: Path) -> int:
    """Resolve the configured dashboard port (.env -> env -> default 8080)."""
    dotenv_port = _env_port(repo, "DASHBOARD_PORT")
    if dotenv_port is not None:
        return dotenv_port
    envp = os.environ.get("DASHBOARD_PORT")
    if envp and envp.isdigit():
        return int(envp)
    return DASHBOARD_DEFAULT_PORT


def _ports_state_file(repo: Path) -> Path:
    return data_dir(repo) / "ports_state.json"


def sync_ports_state(repo: Path, proxy: int | None = None,
                     dashboard: int | None = None) -> None:
    """Mirror the effective ports into data/ports_state.json.

    .env stays the single source of truth; this keeps the state file a
    faithful copy instead of a competing one (``atlas ports show``, the
    harness registry and the dashboard read it). Unrelated keys —
    including per-harness configuration records — are preserved.
    """
    state_file = _ports_state_file(repo)
    state: dict = {}
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("proxy", {})
    state.setdefault("dashboard", {})
    entry_p = state["proxy"] if isinstance(state["proxy"], dict) else {}
    entry_d = state["dashboard"] if isinstance(state["dashboard"], dict) else {}
    entry_p.setdefault("default_port", PROXY_DEFAULT_PORT)
    entry_d.setdefault("default_port", DASHBOARD_DEFAULT_PORT)
    if proxy is not None:
        entry_p["active_port"] = int(proxy)
    if dashboard is not None:
        entry_d["active_port"] = int(dashboard)
    state["proxy"], state["dashboard"] = entry_p, entry_d
    state.setdefault("harnesses", {})
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_file)


def persist_port(repo: Path, key: str, port: int) -> int:
    """Persist one chosen port to .env + ports_state.json + process env."""
    validate_port(port)
    write_env_port(repo, key, int(port))
    os.environ[key] = str(int(port))
    if key == "LISTEN_PORT":
        sync_ports_state(repo, proxy=int(port))
    elif key == "DASHBOARD_PORT":
        sync_ports_state(repo, dashboard=int(port))
    return int(port)


def ensure_proxy_port(repo: Path, preferred: int | None = None) -> tuple[int, bool]:
    """Return the proxy port to install with, persisting a new selection.

    Priority: explicit *preferred* -> the user's persisted .env choice ->
    the compiled default. A persisted custom port is NEVER replaced by a
    default (or scanned aside) when it is merely occupied right now —
    reinstalls on a machine where Atlas already runs used to silently
    revert 9000 to 8788 and rewrite the listening service's config.
    Occupied persisted/explicit ports are reported via ``changed=False``
    and left untouched for the caller to surface — NEVER silently
    swapped without updating every dependent file. Only a free port is
    accepted; the returned bool reports whether .env was (re)written.
    """
    if preferred is not None:
        validate_port(preferred)
        chosen = int(preferred)
    else:
        chosen = _env_port(repo, "LISTEN_PORT") or PROXY_DEFAULT_PORT
    if not _can_bind("127.0.0.1", chosen):
        # Occupied (typically the already-running Atlas itself). Keep the
        # persisted choice verbatim — writing a different port here would
        # desync .env from the live listener and every dependent config.
        os.environ["LISTEN_PORT"] = str(chosen)
        return chosen, False
    if _env_port(repo, "LISTEN_PORT") == chosen:
        os.environ["LISTEN_PORT"] = str(chosen)
        return chosen, False
    persist_port(repo, "LISTEN_PORT", chosen)
    return chosen, True


def ensure_dashboard_port(repo: Path, preferred: int | None = None) -> tuple[int, bool]:
    """Dashboard counterpart of :func:`ensure_proxy_port` (same contract)."""
    if preferred is not None:
        validate_port(preferred)
        chosen = int(preferred)
    else:
        chosen = _env_port(repo, "DASHBOARD_PORT") or DASHBOARD_DEFAULT_PORT
    if not _can_bind("127.0.0.1", chosen):
        os.environ["DASHBOARD_PORT"] = str(chosen)
        return chosen, False
    if _env_port(repo, "DASHBOARD_PORT") == chosen:
        os.environ["DASHBOARD_PORT"] = str(chosen)
        return chosen, False
    persist_port(repo, "DASHBOARD_PORT", chosen)
    return chosen, True


__all__ = [
    "detect_os", "is_windows",
    "repo_root", "venv_python", "venv_python_exists",
    "key_file", "runtime_provider_file", "log_file", "pid_file",
    "ensure_data_dirs", "create_venv", "install_requirements",
    "deps_importable", "bootstrap",
    "read_keys", "append_keys", "key_prefix_ok", "KEY_PREFIXES",
    "proxy_port", "health_url", "write_runtime_provider",
    "health_check", "is_port_in_use",
    "_os_module", "verify_startup", "uninstall_runtime", "start_proxy",
]
