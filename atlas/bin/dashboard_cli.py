"""atlas dashboard — CLI commands for the dashboard (lifecycle, service, setup).

Imported by atlas/bin/atlas. Kept separate so the core CLI stays untouched.

The dashboard ships as a systemd unit (atlas-dashboard.service). These commands
drive systemd when it is present and fall back to a pidfile when it is not, so
the CLI works on a bare install too. The proxy's own supervisor is never
assumed.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)

CONSOLE = _make_console()

SERVICE = os.environ.get("ATLAS_SERVICE_NAME", "atlas-dashboard.service")


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _venv_py() -> Path:
    p = _repo_root() / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return p if p.exists() else Path(sys.executable)


def _with_path(fn):
    root = str(_repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    return fn()


def _systemd() -> bool:
    """True when systemd is PID 1 and systemctl is usable."""
    if not shutil.which("systemctl"):
        return False
    try:
        return Path("/proc/1/comm").read_text().strip() == "systemd"
    except OSError:
        return False


_SCOPE: str | None = None


def _unit_scope() -> str | None:
    """'user' | 'system' | None — which systemd manager owns the unit.

    User installs (onboarding agent) put the unit in the per-user manager;
    driving the system manager instead triggers a polkit/sudo password
    prompt for a service the user already owns. Prefer --user whenever a
    user unit exists; use the system manager only as root (no prompt).
    """
    global _SCOPE
    if _SCOPE is not None:
        return _SCOPE or None
    scope = ""
    if _systemd():
        try:
            r = subprocess.run(["systemctl", "--user", "cat", SERVICE],
                               capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                scope = "user"
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not scope and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                r = subprocess.run(["systemctl", "cat", SERVICE],
                                   capture_output=True, text=True, timeout=15)
                if r.returncode == 0:
                    scope = "system"
            except (OSError, subprocess.TimeoutExpired):
                pass
    _SCOPE = scope
    return scope or None


def _systemctl(action: str) -> tuple[int, str]:
    cmd = ["systemctl"] + (["--user"] if _unit_scope() == "user" else []) + [action, SERVICE]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return p.returncode, (p.stdout + p.stderr).strip()


def _data_dir() -> Path:
    """Canonical data dir — npm passes ATLAS_DATA_DIR, GitHub uses repo/data."""
    override = os.environ.get("ATLAS_DATA_DIR")
    return Path(override) if override else _repo_root() / "data"


def _dashboard_pidfile() -> Path:
    return _data_dir() / "dashboard.pid"


def _dashboard_pid() -> int | None:
    """Pidfile pid IF it still names a live dashboard process, else None.

    PID-reuse guard: a stale pidfile must neither report "running" nor
    become a kill target. Identity is checked via /proc cmdline where
    available (dashboard.api.main), with tasklist/ps fallbacks inside
    runtime_pkg.base.pid_identity_ok.
    """
    pidf = _dashboard_pidfile()
    if not pidf.exists():
        return None
    try:
        pid = int(pidf.read_text().strip())
    except (OSError, ValueError):
        pidf.unlink(missing_ok=True)
        return None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from runtime_pkg.base import _pid_identity_state
        state = _pid_identity_state(pid, ("dashboard.api",))
        if state is True:
            return pid
        if state is None:
            # Identity unknowable on this platform (no procfs / ps
            # restricted): a live PID is the best signal available for
            # status purposes; cmd_stop re-verifies strictly below.
            try:
                os.kill(pid, 0)
                return pid
            except OSError:
                pass
    except Exception:
        pass
    pidf.unlink(missing_ok=True)
    return None


def _running() -> bool:
    """Is the dashboard up? systemd first, pidfile second."""
    if _unit_scope():
        rc, out = _systemctl("show")
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("ActiveState="):
                    return line.split("=", 1)[1].strip() == "active"
    return _dashboard_pid() is not None


def _admin_configured() -> bool:
    """True when a dashboard admin exists (checked in-process, no HTTP)."""
    def _run():
        from dashboard.api import db, security
        db.init_db()
        return security.admin_exists()
    try:
        return bool(_with_path(_run))
    except Exception:
        return False


def cmd_start(args) -> int:
    if _running():
        CONSOLE.print("[green]Dashboard already running.[/green]")
        return 0
    # First-admin creation happens ONLY in the setup wizard, before the
    # dashboard is ever started/exposed (engineering cleanup Stage 2).
    # Starting an unconfigured dashboard would serve the first-come
    # setup screen to anyone who can reach the port — refuse instead.
    # The systemd path is exempt: the unit is only installed by the
    # wizard/installer after admin creation, so a systemd-managed start
    # implies a configured install.
    if not _unit_scope() and not _admin_configured():
        CONSOLE.print("[red]Dashboard is not configured yet (no administrator).[/red]")
        CONSOLE.print("[dim]Run the setup wizard to create the dashboard admin first:[/dim]")
        CONSOLE.print("[dim]  atlas install        (npm install)[/dim]")
        CONSOLE.print("[dim]  ./install.sh         (GitHub install)[/dim]")
        return 1
    if _unit_scope():
        rc, out = _systemctl("start")
        CONSOLE.print("[green]Dashboard started via systemd.[/green]" if rc == 0
                      else f"[red]{out}[/red]")
        return rc
    pid = _dashboard_pidfile()
    log = _data_dir() / "dashboard.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as fh:
        proc = subprocess.Popen(
            [str(_venv_py()), "-m", "dashboard.api.main"],
            cwd=str(_repo_root()), stdout=fh, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    pid.write_text(str(proc.pid))
    CONSOLE.print(f"[green]Dashboard started (pid={proc.pid}).[/green]  log={log}")
    return 0


def cmd_stop(args) -> int:
    if _unit_scope():
        rc, out = _systemctl("stop")
        CONSOLE.print("[green]Dashboard stopped.[/green]" if rc == 0 else f"[red]{out}[/red]")
        return rc
    pid = _dashboard_pid()  # identity-checked; None => stale/recycled
    if pid is None:
        CONSOLE.print("[yellow]Dashboard not running.[/yellow]")
        return 0
    # Strict re-verification before signalling, tri-state:
    #   True  -> verified ours: signal.
    #   False -> PROVABLY foreign: refuse unconditionally (the
    #            ATLAS_ALLOW_UNVERIFIABLE_PID_KILL override must never
    #            authorise killing a known-stranger process).
    #   None  -> unverifiable: refuse unless the explicit override is set.
    # FAIL CLOSED on verifier exceptions too.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from runtime_pkg.base import _pid_identity_state
        state = _pid_identity_state(pid, ("dashboard.api",))
    except Exception:
        CONSOLE.print(
            "[red]Dashboard pid identity check failed; refusing to signal it.[/red]")
        return 1
    if state is False:
        CONSOLE.print(
            "[red]Dashboard pidfile names a foreign process; refusing to signal it.[/red]")
        return 1
    if state is None \
            and os.environ.get("ATLAS_ALLOW_UNVERIFIABLE_PID_KILL") != "1":
        CONSOLE.print(
            "[yellow]Dashboard pid identity could not be verified; "
            "refusing to signal it. Set ATLAS_ALLOW_UNVERIFIABLE_PID_KILL=1 "
            "to override.[/yellow]")
        return 1
    try:
        os.kill(pid, 15)
    except (OSError, ValueError):
        pass
    _dashboard_pidfile().unlink(missing_ok=True)
    CONSOLE.print("[green]Dashboard stopped.[/green]")
    return 0


def cmd_restart(args) -> int:
    if _unit_scope():
        rc, out = _systemctl("restart")
        CONSOLE.print("[green]Dashboard restarted.[/green]" if rc == 0 else f"[red]{out}[/red]")
        return rc
    cmd_stop(args)
    return cmd_start(args)


def cmd_status(args) -> int:
    def _run():
        from dashboard.api.config import APP_HOST, APP_PORT
        return APP_HOST, APP_PORT
    host, port = _with_path(_run)
    running = _running()
    CONSOLE.print(f"Dashboard: {'[green]running[/green]' if running else '[yellow]stopped[/yellow]'}")
    if _unit_scope():
        rc, out = _systemctl("show")
        for line in out.splitlines():
            if line.startswith(("ActiveState=", "SubState=", "MainPID=")):
                CONSOLE.print(f"  {line}")
    CONSOLE.print(f"  internal: http://{host}:{port}")
    return 0 if running else 1


def cmd_logs(args) -> int:
    """Tail the dashboard's own log."""
    if _unit_scope():
        # -o cat preserves ANSI colours (default journalctl strips them).
        cmd = ["journalctl"] + (["--user"] if _unit_scope() == "user" else []) + ["-u", SERVICE, "-n", "60", "--no-pager", "-o", "cat"]
        subprocess.run(cmd)
        return 0
    p = _data_dir() / "dashboard.log"
    if not p.exists():
        CONSOLE.print("[yellow]No dashboard log yet.[/yellow]")
        return 1
    lines = p.read_text(errors="replace").splitlines()[-60:]
    for ln in lines:
        CONSOLE.print(ln)
    return 0


def cmd_change_password(args) -> int:
    """Change the dashboard admin password."""
    import sys

    from rich.prompt import Confirm

    CONSOLE.print("[bold]Dashboard — change password[/bold]")
    CONSOLE.print()

    def _read_password(prompt: str) -> str:
        """Read password from stdin - works in all environments."""
        # Try getpass first (for real TTY)
        if sys.stdin.isatty():
            import getpass
            try:
                return getpass.getpass(prompt)
            except (EOFError, OSError, Exception):
                pass
        # Fallback: read directly from stdin with visible prompt
        # In non-TTY environments, we can't hide input anyway
        CONSOLE.print(f"  {prompt.strip()}: ", end="")
        try:
            return sys.stdin.readline().rstrip("\n")
        except Exception:
            return ""

    # Get current password
    current = _read_password("  Current password")
    if not current:
        CONSOLE.print("[red]No password entered.[/red]")
        return 1

    # Get new password
    new1 = _read_password("  New password")
    if not new1:
        CONSOLE.print("[red]No new password entered.[/red]")
        return 1

    new2 = _read_password("  Confirm new password")
    if new1 != new2:
        CONSOLE.print("[red]Passwords do not match.[/red]")
        return 1

    # Confirm (EOF/pipe-safe: declining is the default outcome)
    try:
        confirmed = Confirm.ask("  Change password? (revokes all other sessions)", default=False)
    except (EOFError, KeyboardInterrupt):
        confirmed = False
    if not confirmed:
        CONSOLE.print("[yellow]Cancelled.[/yellow]")
        return 0

    # Execute via API
    def _run():
        from dashboard.api import db, security
        db.init_db()
        admin = security.get_admin()
        if not admin:
            return False, "No administrator configured"

        ok, _ = security.verify_password(current, admin["password_hash"])
        if not ok:
            return False, "Current password is incorrect"

        ok, msg = security.password_strength_ok(new1)
        if not ok:
            return False, msg

        if security.password_reused(new1):
            return False, "Password was used recently. Choose a different one."

        new_hash = security.hash_password(new1)
        security.record_password_history(admin["password_hash"])
        ts = db.now()
        with db.connect() as conn:
            conn.execute(
                "UPDATE admin SET password_hash = ?, password_changed_at = ? WHERE id = 1",
                (new_hash, ts),
            )

        sid = ""  # no session here; this is a CLI command
        n = security.revoke_all_sessions(except_sid=sid)
        security.audit("password_changed", admin["username"], "cli", f"revoked={n}")
        return True, f"Password changed. Revoked {n} other session(s)."

    result, msg = _with_path(_run)
    if result:
        CONSOLE.print(f"[green]✓ {msg}[/green]")
        return 0
    else:
        CONSOLE.print(f"[red]✘ {msg}[/red]")
        return 1


def cmd_change_port(args) -> int:
    """Change the dashboard listen port (updates .env and restarts if running).

    Persistence delegates to ports_cli (line-preserving, atomic, 0600 .env
    write via _write_env_port + ports_state.json sync) — the previous
    implementation rewrote .env from a parsed dict, destroying comments and
    formatting, with no confirmation and no occupancy check.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import ports_cli
    except Exception as e:
        CONSOLE.print(f"[red]ports helpers unavailable: {e}[/red]")
        return 1

    from rich.prompt import Confirm

    CONSOLE.print("[bold]Dashboard — change port[/bold]")
    CONSOLE.print()

    try:
        current = ports_cli.get_dashboard_port()
    except Exception:
        current = 8080
    CONSOLE.print(f"  Current port: [cyan]{current}[/cyan]")

    # Prompt (TTY or piped stdin both handled; EOF aborts cleanly).
    if sys.stdin.isatty():
        from rich.prompt import Prompt
        raw = Prompt.ask("  New port", default=str(current))
    else:
        CONSOLE.print(f"  New port [{current}]: ", end="")
        try:
            raw = sys.stdin.readline().rstrip("\n") or str(current)
        except Exception:
            raw = str(current)
    try:
        port = int(raw)
        if not (1 <= port <= 65535):
            raise ValueError
    except ValueError:
        CONSOLE.print("[red]Invalid port (1-65535).[/red]")
        return 1

    if port == current:
        CONSOLE.print("[yellow]Port unchanged.[/yellow]")
        return 0

    if ports_cli.is_port_occupied(port) and not _running_on_port(port):
        CONSOLE.print(f"[red]Port {port} is already in use.[/red]")
        return 1

    try:
        if not Confirm.ask(f"  Set DASHBOARD_PORT={port}? The dashboard will restart.",
                           default=False):
            CONSOLE.print("[yellow]Cancelled.[/yellow]")
            return 0
    except (EOFError, KeyboardInterrupt):
        CONSOLE.print("[yellow]Cancelled.[/yellow]")
        return 0

    ports_cli._write_env_port("DASHBOARD_PORT", port)
    try:
        ports_cli._update_state(new_dashboard_port=port)
    except Exception:
        pass  # state sync is best-effort; .env is the source of truth
    CONSOLE.print(f"[green]✓ Updated .env: DASHBOARD_PORT={port}[/green]")

    if _unit_scope():
        CONSOLE.print("  Restarting dashboard via systemd...")
        rc, out = _systemctl("restart")
        if rc == 0:
            CONSOLE.print("[green]✓ Dashboard restarted with new port[/green]")
        else:
            CONSOLE.print(f"[red]✘ Restart failed: {out}[/red]")
            return 1
    elif _running():
        CONSOLE.print("[yellow]Dashboard is running (pidfile mode). Restart manually:[/yellow]")
        CONSOLE.print("  atlas dashboard stop && atlas dashboard start")
    else:
        CONSOLE.print("[dim]Dashboard not running — new port takes effect on next start.[/dim]")
    return 0


def _running_on_port(port: int) -> bool:
    """True when the known dashboard pidfile process exists (best effort)."""
    return _running()

def cmd_update(args) -> int:
    """`atlas dashboard update` — full Atlas update (pull + deps + frontend
    rebuild + dashboard restart). This subcommand didn't exist, so the
    natural command errored while `atlas update` pulled code only and
    left a stale frontend being served."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import updater
    return updater.run_update(_repo_root())


DASHBOARD_SUBCOMMANDS = {
    "update": cmd_update,
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "status": cmd_status,
    "logs": cmd_logs,
    "change-password": cmd_change_password,
    "change-port": cmd_change_port,
    "set-port": cmd_change_port,
}


def dispatch(args) -> int:
    sub = getattr(args, "dashboard_command", None)
    if not sub:
        CONSOLE.print("[bold]atlas dashboard[/bold] <update|start|stop|restart|status|logs|change-password|change-port>")
        return 0
    handler = DASHBOARD_SUBCOMMANDS.get(sub)
    if not handler:
        CONSOLE.print(f"[red]Unknown dashboard command: {sub}[/red]")
        return 2
    return handler(args)