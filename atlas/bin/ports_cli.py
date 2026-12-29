"""atlas ports — manage proxy/dashboard ports and sync harness configs.

Usage:
    atlas ports               -> interactive menu
    atlas ports show          -> display current configuration
    atlas ports proxy 9000    -> change proxy port
    atlas ports dashboard 9001 -> change dashboard port
    atlas ports set 9000 9001 -> change both ports
    atlas ports reset         -> restore default ports (8788/8080)
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)
from rich.prompt import Confirm, Prompt
from rich.table import Table

CONSOLE = _make_console()

PROXY_DEFAULT = 8788
DASHBOARD_DEFAULT = 8080
HOST = "127.0.0.1"

# ---------------------------------------------------------------------------
# Repo / config discovery
# ---------------------------------------------------------------------------
def _find_repo_root() -> Path:
    here = Path(__file__).resolve().parent  # atlas/bin
    candidate = here.parent.parent
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


def _data_dir() -> Path:
    override = os.environ.get("ATLAS_DATA_DIR")
    if override:
        return Path(override)
    return _find_repo_root() / "data"


REPO_ROOT = _find_repo_root()


def _env_file() -> Path:
    """The .env every Atlas process reads/writes (single source of truth).

    Delegates to runtime.env_file_path so npm installs
    (``ATLAS_ENV_FILE`` / ``ATLAS_DATA_DIR``) write the same file the
    dashboard reads — previously this hardcoded ``<repo>/.env``, landing
    port changes in the immutable npm install tree. Falls back to the
    same priority inline if runtime cannot be imported (e.g. test env).
    """
    try:
        return _load_runtime_module().env_file_path(REPO_ROOT)
    except Exception:
        explicit = os.environ.get("ATLAS_ENV_FILE")
        if explicit:
            return Path(explicit)
        return _data_dir() / ".env"


# Module-level alias kept for importers/tests that read ports_cli.ENV_FILE;
# callers inside this module use _env_file() so env changes are honoured.
ENV_FILE = _env_file()


# ---------------------------------------------------------------------------
# Port resolution (single source of truth: .env > env var > default)
# ---------------------------------------------------------------------------
def _read_env() -> dict[str, str]:
    data: dict[str, str] = {}
    env_file = _env_file()
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def get_proxy_port() -> int:
    env = _read_env()
    if "LISTEN_PORT" in env and env["LISTEN_PORT"].isdigit():
        return int(env["LISTEN_PORT"])
    ep = os.environ.get("LISTEN_PORT", "")
    if ep.isdigit():
        return int(ep)
    return PROXY_DEFAULT


def get_dashboard_port() -> int:
    env = _read_env()
    if "DASHBOARD_PORT" in env and env["DASHBOARD_PORT"].isdigit():
        return int(env["DASHBOARD_PORT"])
    dp = os.environ.get("DASHBOARD_PORT", "")
    if dp.isdigit():
        return int(dp)
    return DASHBOARD_DEFAULT


def proxy_base_url(port: int) -> str:
    return f"http://{HOST}:{port}/v1"


def dashboard_url(port: int) -> str:
    return f"http://{HOST}:{port}"


# ---------------------------------------------------------------------------
# Validation / occupancy
# ---------------------------------------------------------------------------
def validate_port(port: int) -> None:
    if not (1 <= port <= 65535):
        raise ValueError(f"Port {port} is out of valid range (1-65535)")


def is_port_occupied(port: int, host: str = HOST) -> bool:
    """True if *port* is already bound on *host* (strong bind test)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
        return False
    except OSError:
        return True


# ---------------------------------------------------------------------------
# Persistence (.env is the single source of truth)
# ---------------------------------------------------------------------------
def _write_env_port(key: str, value: int) -> None:
    """Set KEY=value in .env, preserving all other lines verbatim. Atomic."""
    env_file = _env_file()
    lines: list[str] = []
    if env_file.exists():
        lines = env_file.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    found = False
    for ln in lines:
        if ln.strip().startswith(f"{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(ln)
    if not found:
        out.append(f"{key}={value}")
    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_name(env_file.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, env_file)
    finally:
        try:
            os.chmod(env_file, 0o600)
        except OSError:
            pass


def _update_state(new_proxy_port: int | None = None,
                  new_dashboard_port: int | None = None) -> None:
    """Update ports_state.json with new active ports."""
    state_file = _data_dir() / "ports_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    import json as _json
    state = {}
    if state_file.exists():
        try:
            state = _json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    state.setdefault("proxy", {"active_port": PROXY_DEFAULT, "default_port": PROXY_DEFAULT})
    state.setdefault("dashboard", {"active_port": DASHBOARD_DEFAULT, "default_port": DASHBOARD_DEFAULT})
    state.setdefault("harnesses", {
        "codex": {"configured": False, "active_proxy_port": None},
        "claude": {"configured": False, "active_proxy_port": None},
        "hermes": {"configured": False, "active_proxy_port": None},
        "opencode": {"configured": False, "active_proxy_port": None},
        "pi": {"configured": False, "active_proxy_port": None},
    })
    if new_proxy_port is not None:
        state["proxy"]["active_port"] = new_proxy_port
    if new_dashboard_port is not None:
        state["dashboard"]["active_port"] = new_dashboard_port
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(_json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_file)


# ---------------------------------------------------------------------------
# Service lifecycle — use the runtime abstraction (systemd-user/tmux/nohup/etc.)
# ---------------------------------------------------------------------------
def _load_runtime_module():
    """Load atlas/bin/runtime.py by file path (runtime.load_runtime)."""
    import importlib.util
    cached = sys.modules.get("_atlas_runtime")
    if cached is not None:
        return cached
    path = REPO_ROOT / "atlas" / "bin" / "runtime.py"
    spec = importlib.util.spec_from_file_location("_atlas_runtime", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load runtime from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_runtime"] = module
    spec.loader.exec_module(module)
    return module


def _get_runtime():
    """Get the active Runtime implementation for this Atlas install."""
    _get_runtime_impl = _load_runtime_module().get_runtime
    venv_py = REPO_ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    service_name = os.environ.get("ATLAS_SERVICE_NAME", "atlas-proxy.service")
    return _get_runtime_impl(REPO_ROOT, venv_py, service_name)


def _proxy_running() -> bool:
    """Check if the proxy is healthy on its current port."""
    import urllib.request
    port = get_proxy_port()
    url = f"http://{HOST}:{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2.0) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _dashboard_running() -> bool:
    """Check if the dashboard is healthy on its current port."""
    import urllib.request
    port = get_dashboard_port()
    url = f"http://{HOST}:{port}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2.0) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _restart_proxy() -> bool:
    """Restart the proxy service using the configured runtime. Returns True on success."""
    # The systemd path reads .env via EnvironmentFile and ignores this;
    # the tmux/nohup/windows/launchd launchers now inject LISTEN_PORT from
    # .env themselves. Exporting ATLAS_PROXY_URL keeps any helper that
    # resolves the proxy URL from the environment pointed at the new port
    # instead of a stale compiled-in default.
    os.environ.setdefault(
        "ATLAS_PROXY_URL", f"http://{HOST}:{get_proxy_port()}")
    try:
        rt = _get_runtime()
    except Exception as e:
        CONSOLE.print(f"[red]  Failed to get runtime: {e}[/red]")
        return False

    ok, msg = rt.stop()
    if not ok:
        CONSOLE.print(f"[red]  Proxy stop failed: {msg}[/red]")
        return False

    time.sleep(1)

    ok, msg = rt.start()
    if not ok:
        CONSOLE.print(f"[red]  Proxy start failed: {msg}[/red]")
        return False

    # Verify
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _proxy_running():
            return True
        time.sleep(0.5)
    return False


def _restart_dashboard() -> bool:
    """Restart the dashboard service. Returns True on success."""
    # Try systemd first (dashboard is typically managed by systemd)
    if shutil.which("systemctl"):
        try:
            is_systemd = Path("/proc/1/comm").read_text().strip() == "systemd"
        except OSError:
            is_systemd = False
        if is_systemd:
            # User installs own a --user unit; system manager would demand
            # a polkit/sudo password. Prefer --user, system only as root.
            scope = None
            if _run(["systemctl", "--user", "cat", "atlas-dashboard.service"], timeout=15).returncode == 0:
                scope = ["--user"]
            elif hasattr(os, "geteuid") and os.geteuid() == 0 and _run(
                    ["systemctl", "cat", "atlas-dashboard.service"], timeout=15).returncode == 0:
                scope = []
            result = (_run(["systemctl", *scope, "restart", "atlas-dashboard.service"], timeout=60)
                      if scope is not None else None)
            if result is not None:
                if result.returncode != 0:
                    CONSOLE.print(f"[red]  systemctl restart failed (exit {result.returncode})[/red]")
                    if result.stderr:
                        CONSOLE.print(dim(result.stderr.strip()))
                    return False
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if _dashboard_running():
                        return True
                    time.sleep(0.5)
                return False
            # no usable unit: fall through to dashboard CLI below

    # Fallback: use atlas dashboard CLI
    bin_name = _atlas_bin()
    for cmd in ([bin_name, "dashboard", "stop"], [bin_name, "dashboard", "start"]):
        result = _run(cmd, timeout=60)
        if result.returncode != 0:
            CONSOLE.print(f"[red]  {' '.join(cmd)} failed (exit {result.returncode})[/red]")
            if result.stderr:
                CONSOLE.print(dim(result.stderr.strip()))
            return False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _dashboard_running():
            return True
        time.sleep(0.5)
    return False


def _atlas_bin() -> str:
    """Return the atlas CLI command name to use for service lifecycle."""
    return os.environ.get("ATLAS_BIN_NAME", "atlas")


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------------------
# Harness sync (proxy port changes only)
# ---------------------------------------------------------------------------
def _sync_harnesses(old_port: int, new_port: int) -> dict[str, str]:
    """Update all Atlas-configured harnesses from old_port to new_port.

    Returns a dict of harness_id -> status message.
    """
    results: dict[str, str] = {}
    sys.path.insert(0, str(REPO_ROOT / "atlas" / "bin"))
    try:
        from harness.core import (
            _load_adapter,
            get_configured_harnesses,
            record_harness_configured,
        )
    except Exception as e:
        CONSOLE.print(f"[yellow]  Could not load harness module: {e}[/yellow]")
        return results

    new_base = f"http://{HOST}:{new_port}"
    new_openai = f"{new_base}/v1"

    try:
        configured = get_configured_harnesses()
    except Exception as e:
        CONSOLE.print(f"[yellow]  Could not list configured harnesses: {e}[/yellow]")
        return results

    for harness_id in configured:
        try:
            adapter = _load_adapter(harness_id)
        except Exception as e:
            results[harness_id] = f"failed to load adapter: {e}"
            continue

        # Check current routing state from the live config file
        try:
            cs = adapter.config_state()
        except Exception as e:
            results[harness_id] = f"config_state failed: {e}"
            continue

        endpoint = cs.get("endpoint", "") or ""

        # Update any Atlas-configured harness that is NOT already on the
        # new port. The previous rule only touched configs sitting exactly
        # on the old port — after a partial/failed earlier change (or a
        # reinstall that reverted .env) a harness could be stranded on a
        # third port forever, still "configured" but pointing nowhere.
        already_new = bool(endpoint) and (
            new_base in endpoint or f":{new_port}/" in endpoint
            or endpoint.rstrip("/").endswith(f":{new_port}"))
        if already_new:
            results[harness_id] = f"already on {new_openai} — skipping"
            continue

        # Plan and apply the change
        try:
            result = adapter.inspect_and_plan()
        except Exception as e:
            results[harness_id] = f"inspect_and_plan failed: {e}"
            continue

        if not result.changes:
            results[harness_id] = "already up to date"
            continue

        # Backup + apply. Register the journal in the thread-local ctx
        # AND pass it explicitly to _rollback: the old code created a
        # local journal, never registered it, and _rollback() read only
        # the ctx — so verification-failure rollback silently no-opped
        # while reporting "(rolled back)".
        from harness.core import (
            _atomic_write,
            _backup,
            _rollback,
            _RollbackJournal,
        )
        try:
            from harness.core import _persist_journal
        except ImportError:  # older core without persisted manifests
            _persist_journal = lambda harness, journal: None  # noqa: E731
        try:
            from harness.core import _set_ctx_journal
        except ImportError:  # older core without the registrar
            _set_ctx_journal = lambda journal, harness="": None  # noqa: E731
        journal = _RollbackJournal()
        _set_ctx_journal(journal, harness_id)
        try:
            _backup(result.changes)
            # Record BEFORE write + persist the manifest after each record
            # (mirrors harness.core.dispatch): a signal/SIGKILL between
            # write and record would otherwise leave an applied file with
            # no journal entry, and without the manifest `--rollback`
            # cannot recover a port sync killed mid-loop.
            for change in result.changes:
                journal.record(change)
                _persist_journal(harness_id, journal)
                _atomic_write(change.path, change.new_content, change.mode)
            # Verify
            ok, vmsg = adapter.verify()
            if ok:
                record_harness_configured(harness_id, new_port)
                results[harness_id] = f"updated to {new_openai}"
                _set_ctx_journal(None)
                _persist_journal(harness_id, None)
            else:
                # Rollback — explicit journal, verified by re-inspection.
                # Newly-created files (original None) count as restored
                # when they no longer exist.
                _rollback(f"harness {harness_id} verification failed: {vmsg}",
                          journal=journal)
                restored = []
                for c in result.changes:
                    if c.original_content is None:
                        if not c.path.exists():
                            restored.append(c.path)
                    elif c.path.exists() and c.path.read_text(
                            encoding="utf-8", errors="replace") == c.original_content:
                        restored.append(c.path)
                if len(restored) == len(result.changes) or not result.changes:
                    results[harness_id] = (
                        f"verification failed: {vmsg} (rolled back)")
                else:
                    results[harness_id] = (
                        f"verification failed: {vmsg} "
                        f"(ROLLBACK INCOMPLETE: {len(result.changes) - len(restored)}"
                        " file(s) differ from original — restore manually from "
                        f"{result.changes[0].path.name}.atlas-bak-* backups)")
        except Exception as e:
            rollback_note = ""
            try:
                _rollback(f"harness {harness_id} update failed: {e}",
                          journal=journal)
                # Verify restore on the exception path too (previously
                # reported without checking).
                _bad = []
                for c in result.changes:
                    if c.original_content is None:
                        if c.path.exists():
                            _bad.append(c.path)
                    elif not c.path.exists() or c.path.read_text(
                            encoding="utf-8", errors="replace") != c.original_content:
                        _bad.append(c.path)
                rollback_note = (
                    " (ROLLBACK INCOMPLETE — restore manually from "
                    ".atlas-bak-* backups)" if _bad else " (rolled back)")
            except Exception:
                rollback_note = " (ROLLBACK FAILED — restore manually)"
            results[harness_id] = f"update failed: {e}{rollback_note}"
        finally:
            _set_ctx_journal(None)

    return results


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------
def dim(t: str) -> str:
    return f"[dim]{t}[/dim]"


def green(t: str) -> str:
    return f"[green]{t}[/green]"


def red(t: str) -> str:
    return f"[red]{t}[/red]"


def yellow(t: str) -> str:
    return f"[yellow]{t}[/yellow]"


def show_config() -> int:
    """Display current port configuration."""
    proxy_port = get_proxy_port()
    dash_port = get_dashboard_port()

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="bold", width=20)
    table.add_column()

    table.add_row("PROXY SERVER", f"{HOST}:{proxy_port}")
    table.add_row("Proxy API endpoint", proxy_base_url(proxy_port))
    table.add_row("", "")
    table.add_row("DASHBOARD SERVER", f"{HOST}:{dash_port}")
    table.add_row("Dashboard URL", dashboard_url(dash_port))

    CONSOLE.print("\n[bold]ATLAS — PORT CONFIGURATION[/bold]\n")
    CONSOLE.print(table)
    CONSOLE.print()

    # Show state file info
    state_file = _data_dir() / "ports_state.json"
    if state_file.exists():
        CONSOLE.print(f"[dim]State file: {state_file}[/dim]")
    CONSOLE.print(f"[dim].env: {_env_file()}[/dim]\n")
    return 0


def _prompt_port(current: int, label: str) -> int | None:
    """Prompt for a new port interactively. Returns None if cancelled."""
    CONSOLE.print(f"\nCurrent {label} port: [cyan]{current}[/cyan]")
    raw = Prompt.ask(f"Enter new {label} port", default=str(current))
    try:
        port = int(raw.strip())
    except ValueError:
        CONSOLE.print(red(f"Invalid port: {raw!r} (must be an integer)"))
        return None
    validate_port(port)
    if port == current:
        CONSOLE.print(yellow(f"{label} port unchanged ({port})."))
        return None
    return port


def _confirm_apply(current: int, new: int, label: str) -> bool:
    CONSOLE.print()
    CONSOLE.print(f"  Current: {current}")
    CONSOLE.print(f"  New:     {new}")
    return Confirm.ask(f"Apply this {label} port change?", default=True)


def _apply_proxy_port(new_port: int, interactive: bool = True) -> int:
    """Change the proxy port. Returns exit code."""
    current = get_proxy_port()
    validate_port(new_port)

    if new_port == current:
        CONSOLE.print(yellow(f"Proxy port already {current}."))
        return 0

    if is_port_occupied(new_port):
        CONSOLE.print(red(f"Port {new_port} is already occupied by another process."))
        CONSOLE.print("  Free the port and try again. No fallback is applied.")
        return 1

    if interactive:
        if not _confirm_apply(current, new_port, "proxy"):
            CONSOLE.print(yellow("Cancelled."))
            return 0

    CONSOLE.print(f"\n[bold]Changing proxy port: {current} -> {new_port}[/bold]")

    # Persist FIRST (.env + ports_state.json) so no failure below can leave
    # the two disagreeing — previously state was written last, which is how
    # ports_state.json ended up contradicting .env on this very host.
    _write_env_port("LISTEN_PORT", new_port)
    _update_state(new_proxy_port=new_port)
    os.environ["LISTEN_PORT"] = str(new_port)
    CONSOLE.print(green(f"  [OK] Proxy port updated: {current} -> {new_port}"))
    CONSOLE.print(green("  [OK] Configuration saved."))

    # Restart proxy only
    CONSOLE.print("  Restarting proxy...")
    if not _restart_proxy():
        CONSOLE.print(red("  [ERR] Proxy restart failed."))
        CONSOLE.print("  Recovery: check .env syntax, free the port, inspect proxy logs.")
        return 1
    CONSOLE.print(green("  [OK] Proxy restarted successfully."))

    # Verify
    if not _proxy_running():
        CONSOLE.print(red("  [ERR] Proxy did not become healthy on the new port."))
        return 1

    # Sync harnesses — best-effort: the port change + restart already
    # succeeded, so a sync failure must warn, never crash the command.
    CONSOLE.print("\n  Synchronising harnesses...")
    try:
        sync_results = _sync_harnesses(current, new_port)
    except Exception as e:
        CONSOLE.print(yellow(f"  [WARN] harness sync failed: {e}"))
        CONSOLE.print(dim("  Proxy is on the new port; re-run `atlas ports` to retry sync."))
        sync_results = {}
    for harness_id, msg in sync_results.items():
        status = "OK" if "updated" in msg or "already" in msg else "WARN"
        CONSOLE.print(f"  [{status}] {harness_id}: {msg}")

    CONSOLE.print()
    CONSOLE.print(green(f"New API endpoint: {proxy_base_url(new_port)}"))
    return 0


def _apply_dashboard_port(new_port: int, interactive: bool = True) -> int:
    """Change the dashboard port. Returns exit code."""
    current = get_dashboard_port()
    validate_port(new_port)

    if new_port == current:
        CONSOLE.print(yellow(f"Dashboard port already {current}."))
        return 0

    if is_port_occupied(new_port):
        CONSOLE.print(red(f"Port {new_port} is already occupied by another process."))
        CONSOLE.print("  Free the port and try again. No fallback is applied.")
        return 1

    if interactive:
        if not _confirm_apply(current, new_port, "dashboard"):
            CONSOLE.print(yellow("Cancelled."))
            return 0

    CONSOLE.print(f"\n[bold]Changing dashboard port: {current} -> {new_port}[/bold]")

    # Persist FIRST (.env + ports_state.json) — see _apply_proxy_port.
    _write_env_port("DASHBOARD_PORT", new_port)
    _update_state(new_dashboard_port=new_port)
    os.environ["DASHBOARD_PORT"] = str(new_port)
    CONSOLE.print(green(f"  [OK] Dashboard port updated: {current} -> {new_port}"))
    CONSOLE.print(green("  [OK] Configuration saved."))

    # Restart dashboard only
    CONSOLE.print("  Restarting dashboard...")
    if not _restart_dashboard():
        CONSOLE.print(red("  [ERR] Dashboard restart failed."))
        CONSOLE.print("  Recovery: check .env syntax, free the port, inspect dashboard logs.")
        return 1
    CONSOLE.print(green("  [OK] Dashboard restarted successfully."))

    # Verify
    if not _dashboard_running():
        CONSOLE.print(red("  [ERR] Dashboard did not become healthy on the new port."))
        return 1

    CONSOLE.print()
    CONSOLE.print(green(f"New dashboard URL: {dashboard_url(new_port)}"))
    return 0


def _apply_both_ports(proxy_port: int, dashboard_port: int, interactive: bool = True) -> int:
    """Change both ports. Returns exit code."""
    current_proxy = get_proxy_port()
    current_dash = get_dashboard_port()

    validate_port(proxy_port)
    validate_port(dashboard_port)

    if proxy_port == current_proxy and dashboard_port == current_dash:
        CONSOLE.print(yellow("Both ports already at requested values."))
        return 0

    # Check occupancy for both before making any changes
    if proxy_port != current_proxy and is_port_occupied(proxy_port):
        CONSOLE.print(red(f"Proxy port {proxy_port} is already occupied."))
        CONSOLE.print("  Free the port and try again. No fallback is applied.")
        return 1
    if dashboard_port != current_dash and is_port_occupied(dashboard_port):
        CONSOLE.print(red(f"Dashboard port {dashboard_port} is already occupied."))
        CONSOLE.print("  Free the port and try again. No fallback is applied.")
        return 1

    if interactive:
        CONSOLE.print()
        CONSOLE.print(f"  Proxy:    {current_proxy} -> {proxy_port}")
        CONSOLE.print(f"  Dashboard: {current_dash} -> {dashboard_port}")
        if not Confirm.ask("Apply both port changes?", default=True):
            CONSOLE.print(yellow("Cancelled."))
            return 0

    rc = 0

    if proxy_port != current_proxy:
        CONSOLE.print(f"\n[bold]Proxy port: {current_proxy} -> {proxy_port}[/bold]")
        _write_env_port("LISTEN_PORT", proxy_port)
        _update_state(new_proxy_port=proxy_port)
        os.environ["LISTEN_PORT"] = str(proxy_port)
        CONSOLE.print(green(f"  [OK] Proxy port updated: {current_proxy} -> {proxy_port}"))
        CONSOLE.print("  Restarting proxy...")
        if not _restart_proxy():
            CONSOLE.print(red("  [ERR] Proxy restart failed."))
            rc = 1
        else:
            CONSOLE.print(green("  [OK] Proxy restarted successfully."))
            if not _proxy_running():
                CONSOLE.print(red("  [ERR] Proxy did not become healthy."))
                rc = 1
            else:
                CONSOLE.print("\n  Synchronising harnesses...")
                try:
                    sync_results = _sync_harnesses(current_proxy, proxy_port)
                except Exception as e:
                    CONSOLE.print(yellow(f"  [WARN] harness sync failed: {e}"))
                    sync_results = {}
                for hid, msg in sync_results.items():
                    status = "OK" if "updated" in msg or "already" in msg else "WARN"
                    CONSOLE.print(f"  [{status}] {hid}: {msg}")

    if dashboard_port != current_dash:
        CONSOLE.print(f"\n[bold]Dashboard port: {current_dash} -> {dashboard_port}[/bold]")
        _write_env_port("DASHBOARD_PORT", dashboard_port)
        _update_state(new_dashboard_port=dashboard_port)
        os.environ["DASHBOARD_PORT"] = str(dashboard_port)
        CONSOLE.print(green(f"  [OK] Dashboard port updated: {current_dash} -> {dashboard_port}"))
        CONSOLE.print("  Restarting dashboard...")
        if not _restart_dashboard():
            CONSOLE.print(red("  [ERR] Dashboard restart failed."))
            rc = 1
        else:
            CONSOLE.print(green("  [OK] Dashboard restarted successfully."))
            if not _dashboard_running():
                CONSOLE.print(red("  [ERR] Dashboard did not become healthy."))
                rc = 1

    CONSOLE.print()
    CONSOLE.print(green(f"New API endpoint: {proxy_base_url(proxy_port)}"))
    CONSOLE.print(green(f"New dashboard URL: {dashboard_url(dashboard_port)}"))
    return rc


def _reset_ports(interactive: bool = True) -> int:
    """Restore default ports (8788/8080). Returns exit code."""
    current_proxy = get_proxy_port()
    current_dash = get_dashboard_port()

    if current_proxy == PROXY_DEFAULT and current_dash == DASHBOARD_DEFAULT:
        CONSOLE.print(green("Ports already at defaults (8788/8080)."))
        return 0

    if interactive:
        CONSOLE.print()
        CONSOLE.print(f"  Proxy:    {current_proxy} -> {PROXY_DEFAULT}")
        CONSOLE.print(f"  Dashboard: {current_dash} -> {DASHBOARD_DEFAULT}")
        if not Confirm.ask("Reset both ports to defaults?", default=True):
            CONSOLE.print(yellow("Cancelled."))
            return 0

    return _apply_both_ports(PROXY_DEFAULT, DASHBOARD_DEFAULT, interactive=False)


# ---------------------------------------------------------------------------
# Interactive menu
# ---------------------------------------------------------------------------
def _interactive_menu() -> int:
    while True:
        proxy_port = get_proxy_port()
        dash_port = get_dashboard_port()

        CONSOLE.print("\n[bold]ATLAS — PORT CONFIGURATION[/bold]\n")
        CONSOLE.print("PROXY SERVER")
        CONSOLE.print(f"  Address: {HOST}:{proxy_port}")
        CONSOLE.print("DASHBOARD SERVER")
        CONSOLE.print(f"  Address: {HOST}:{dash_port}")
        CONSOLE.print("\nSELECT AN ACTION\n")
        CONSOLE.print("  1. Change proxy port")
        CONSOLE.print("  2. Change dashboard port")
        CONSOLE.print("  3. Change both ports")
        CONSOLE.print("  4. View current configuration")
        CONSOLE.print("  5. Exit")

        try:
            choice = Prompt.ask("Select an option [1-5]:", choices=["1", "2", "3", "4", "5"], default="5")
        except (EOFError, KeyboardInterrupt):
            CONSOLE.print("\n")
            return 0

        if choice == "1":
            new_port = _prompt_port(proxy_port, "proxy")
            if new_port is not None:
                return _apply_proxy_port(new_port, interactive=True)
        elif choice == "2":
            new_port = _prompt_port(dash_port, "dashboard")
            if new_port is not None:
                return _apply_dashboard_port(new_port, interactive=True)
        elif choice == "3":
            p_new = _prompt_port(proxy_port, "proxy")
            d_new = _prompt_port(dash_port, "dashboard")
            if p_new is not None and d_new is not None:
                return _apply_both_ports(p_new, d_new, interactive=True)
            elif p_new is not None:
                return _apply_proxy_port(p_new, interactive=True)
            elif d_new is not None:
                return _apply_dashboard_port(d_new, interactive=True)
        elif choice == "4":
            show_config()
        elif choice == "5":
            return 0

    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def dispatch(args) -> int:
    cmd = getattr(args, "ports_command", None)

    if cmd is None or cmd == "":
        # No subcommand — open interactive menu
        return _interactive_menu()

    if cmd == "show":
        return show_config()

    if cmd == "reset":
        return _reset_ports(interactive=True)

    if cmd == "proxy":
        port = getattr(args, "port", None)
        if port is None:
            # Interactive proxy port change
            current = get_proxy_port()
            new_port = _prompt_port(current, "proxy")
            if new_port is None:
                return 0
            return _apply_proxy_port(new_port, interactive=True)
        return _apply_proxy_port(port, interactive=False)

    if cmd == "dashboard":
        port = getattr(args, "port", None)
        if port is None:
            current = get_dashboard_port()
            new_port = _prompt_port(current, "dashboard")
            if new_port is None:
                return 0
            return _apply_dashboard_port(new_port, interactive=True)
        return _apply_dashboard_port(port, interactive=False)

    if cmd == "set":
        proxy_port = getattr(args, "proxy_port", None)
        dashboard_port = getattr(args, "dashboard_port", None)
        if proxy_port is None or dashboard_port is None:
            CONSOLE.print(red("Usage: atlas ports set <proxy-port> <dashboard-port>"))
            return 2
        return _apply_both_ports(proxy_port, dashboard_port, interactive=False)

    CONSOLE.print(red(f"Unknown ports command: {cmd}"))
    return 2
