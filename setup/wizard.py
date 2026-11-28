"""Simplified Atlas installer wizard.

Flow (one command):
    1. Bootstrap   — detect OS, check Python >= 3.10, create venv, install deps
    2. Collect keys — prompt for OpenRouter API key(s), save to key file
    3. Start proxy — launch with a supervisor so it stays alive after exit
    4. Verify      — confirm /health is up and keys are loaded
    5. (Optional)  — install the `atlas` CLI shim for later stop/status
    6. (Optional)  — set the dashboard password and start the dashboard
    7. Exit        — report success, tell user how to stop

No harness configuration. No provider choice (OpenRouter only). No extra steps.
The proxy keeps running after setup finishes.
Cross-platform: Linux, macOS, Windows.
"""
from __future__ import annotations

import importlib
import os
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

import setup.core as core

CONSOLE = Console()


def _intro() -> None:
    title = "[bold underline]Atlas Proxy Setup[/bold underline]"
    body = (
        "This gets the Atlas translation proxy running with your OpenRouter "
        "API keys. Four steps:\n\n"
        "  1. Bootstrap — check Python, create venv, install dependencies\n"
        "  2. Collect keys — enter your OpenRouter API key(s)\n"
        "  3. Start proxy — launch with a supervisor so it stays alive\n"
        "  4. Verify — confirm it's healthy, then exit\n\n"
        "You'll then be offered the optional dashboard: set an admin password "
        "and it starts alongside the proxy.\n\n"
        "Default ports: proxy 8788, dashboard 8080 (change later via 'atlas dashboard change-port').\n"
        "No harness configuration. No extra steps. The proxy keeps running "
        "after setup finishes."
    )
    CONSOLE.print(Panel(Text.from_markup(body), title=title, border_style="cyan"))


def _create_dashboard_admin(repo: Path, venv_py: Path) -> bool:
    """Create the dashboard admin account during wizard.

    Returns True if admin was created or already exists, False on failure/cancel.
    """
    import sys
    from rich.prompt import Prompt, Confirm
    import getpass
    from . import dashboard_setup as dash

    # Check if admin already exists
    try:
        sys.path.insert(0, str(repo))
        from dashboard.api import db, security
        db.init_db()
        if security.admin_exists():
            CONSOLE.print("[yellow]Dashboard admin already exists — keeping it.[/yellow]")
            return True
    except Exception as e:
        CONSOLE.print(f"[red]✘ Could not check admin: {e}[/red]")
        return False
    finally:
        try:
            sys.path.remove(str(repo))
        except ValueError:
            pass

    CONSOLE.print("\n[cyan]Set the dashboard admin password.[/cyan]")
    CONSOLE.print("  [dim]Choose any password you like.[/dim]")

    def _read_password(prompt: str) -> str:
        """Read password with getpass, fallback to Prompt."""
        if sys.stdin.isatty():
            try:
                return getpass.getpass(prompt)
            except (EOFError, OSError, Exception):
                pass
        return Prompt.ask(prompt, password=True)

    pw1 = _read_password("  Password: ")
    if not pw1:
        CONSOLE.print("[red]No password entered — skipping dashboard admin.[/red]")
        return False

    pw2 = _read_password("  Confirm:  ")
    if pw1 != pw2:
        CONSOLE.print("[red]Passwords did not match — skipping dashboard admin.[/red]")
        return False

    # Validate strength
    try:
        sys.path.insert(0, str(repo))
        from dashboard.api.security import password_strength_ok
        ok, msg = password_strength_ok(pw1)
    except Exception:
        ok, msg = True, "ok"
    finally:
        try:
            sys.path.remove(str(repo))
        except ValueError:
            pass

    if not ok:
        CONSOLE.print(f"[red]✘ {msg}[/red]")
        return False

    # Create admin
    try:
        ok, msg = dash._create_admin(repo, venv_py, pw1)
    except Exception as e:
        CONSOLE.print(f"[red]✘ Could not create admin: {e}[/red]")
        return False

    if not ok:
        CONSOLE.print(f"[red]✘ Could not create admin: {msg}[/red]")
        return False

    CONSOLE.print("[green]✓[/green] Dashboard admin created")
    return True


def _collect_keys(repo: Path) -> list[str]:
    """Prompt the user for OpenRouter API keys. Returns the full key list.

    At least one key is required. After each saved key the user is asked
    whether to add another, rather than being re-prompted unconditionally.
    """
    target = core.key_file(repo)
    existing = core.read_keys(target)

    CONSOLE.print("\n[cyan]OpenRouter API keys[/cyan]")
    if existing:
        CONSOLE.print(
            f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]"
        )
        if not Confirm.ask("Add more keys?", default=False):
            return existing

    keys = list(existing)
    while True:
        CONSOLE.print("  Enter your OpenRouter API key(s).")
        while True:
            key = Prompt.ask("API key", default="").strip()
            if not key:
                break
            if key in keys:
                CONSOLE.print("  [yellow]already saved[/yellow]")
                continue
            if not core.key_prefix_ok(key):
                CONSOLE.print(
                    "  [yellow]⚠ warning: does not look like an OpenRouter key "
                    "(expected 'sk-or-' prefix) — saving anyway[/yellow]"
                )
            keys.append(key)
            CONSOLE.print("  [green]✓ API key added.[/green]")
            if not Confirm.ask("Would you like to add another API key?", default=False):
                break

        # A blank key with nothing collected yet means the user must try again.
        if keys:
            break
        CONSOLE.print("  [red]At least one API key is required.[/red]")

    CONSOLE.print("\n[green]✓ API keys saved.[/green]")
    CONSOLE.print("  You can add more API keys at any time by editing:")
    CONSOLE.print(f"  {target}")
    return keys


def _save_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    """Save keys, return (newly_added, total_on_disk)."""
    target = core.key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _os_module():
    """Lazily import the OS-specific setup module (linux_setup / mac_setup / windows_setup)."""
    name = core.detect_os()
    return importlib.import_module(f".{name}_setup", package="setup")


def _start_with_supervisor(repo: Path, osmod) -> tuple[bool, str]:
    """Start the proxy via the OS supervisor so it stays alive after exit.

    Delegates to setup._supervisor.start_proxy -> runtime.install_runtime,
    which picks the best available supervisor (systemd / launchd /
    scheduled-task / tmux / nohup), starts the proxy, health-checks it, and
    persists the choice for later `atlas start/stop/status`.
    """
    try:
        ok, msg = osmod.start_proxy(repo)
    except Exception as e:  # never crash the installer on a supervisor error
        return False, f"supervisor start failed: {type(e).__name__}: {e}"
    return ok, msg


def _install_cli_shim(repo: Path, osmod) -> tuple[bool, str]:
    """Install the `atlas` CLI wrapper on PATH so the user can manage the proxy."""
    try:
        return osmod.install_cli_shim(repo)
    except Exception as e:
        return False, f"CLI shim install failed: {type(e).__name__}: {e}"


def _verify(repo: Path, expected_keys: int) -> tuple[bool, str]:
    """Verify the proxy is healthy and keys are loaded."""
    healthy, hmsg = core.health_check(repo, timeout=15.0)
    if not healthy:
        return False, f"proxy not healthy: {hmsg}"

    actual_keys = core.read_keys(core.key_file(repo))
    if not actual_keys:
        return False, "no OpenRouter keys found in key file"
    if len(actual_keys) < expected_keys:
        return False, f"expected {expected_keys} key(s), found {len(actual_keys)}"

    port = core.proxy_port(repo)
    return True, f"healthy on 127.0.0.1:{port} with {len(actual_keys)} key(s)"


def _start_and_verify(repo: Path, venv_py: Path, expected_keys: int
                      ) -> tuple[bool, str]:
    """Start the proxy with a supervisor and verify it is healthy with keys loaded."""
    osmod = _os_module()
    ok, msg = _start_with_supervisor(repo, osmod)
    if not ok:
        return False, msg

    CONSOLE.print("  Waiting for proxy to become healthy...", end="")
    ok, vmsg = _verify(repo, expected_keys)
    if not ok:
        CONSOLE.print(f" [red]✘[/red]")
        return False, vmsg
    CONSOLE.print(f" [green]✓[/green] {vmsg}")

    return True, vmsg


def _show_summary(repo: Path, added: int, total: int,
                  started_ok: bool, message: str,
                  shim_ok: bool | None = None,
                  shim_msg: str = "",
                  dash: dict | None = None) -> None:
    tbl = Table(show_header=True, header_style="bold cyan",
                box=None, padding=(0, 1))
    tbl.add_column("Step", style="bold")
    tbl.add_column("Status", justify="center", width=8)
    tbl.add_column("Detail", style="dim", overflow="fold")

    port = core.proxy_port(repo)
    kf = core.key_file(repo)

    tbl.add_row("Bootstrap (venv + deps)", "[green]✓[/green]",
                "virtualenv ready")
    tbl.add_row("Keys saved", "[green]✓[/green]",
                f"{added} new, {total} total in {kf.name}")
    started_style = "[green]✓[/green]" if started_ok else "[red]✘[/red]"
    tbl.add_row("Proxy started", started_style, message)
    tbl.add_row(
        "Health check",
        started_style,
        f"listening on 127.0.0.1:{port}" if started_ok else "failed",
    )
    tbl.add_row(
        "Keys loaded",
        started_style,
        f"{total} OpenRouter key(s)" if started_ok else "not verified",
    )
    # Report the CLI's real state. 'skipped' means the user declined; a
    # failure is a failure even when the proxy is healthy.
    if shim_ok is None:
        cli_style, cli_detail = "[yellow]—[/yellow]", shim_msg or "skipped"
    elif shim_ok:
        cli_style, cli_detail = "[green]✓[/green]", shim_msg
    else:
        cli_style, cli_detail = "[red]✘[/red]", shim_msg
    tbl.add_row("CLI (`atlas`)", cli_style, cli_detail)

    # Dashboard row: only shown when the user asked for it.
    if dash and dash.get("wanted"):
        if dash.get("ok"):
            d_style, d_detail = "[green]✓[/green]", dash.get("detail", "")
        else:
            d_style, d_detail = "[red]✘[/red]", dash.get("detail", "failed")
        tbl.add_row("Dashboard", d_style, d_detail)

    CONSOLE.print()
    CONSOLE.print(tbl)


def _show_exit(repo: Path, started_ok: bool,
               shim_ok: bool | None = None,
               dash: dict | None = None) -> None:
    port = core.proxy_port(repo)
    if started_ok:
        CONSOLE.print(f"\n[green]✓ Setup complete![/green]")
        CONSOLE.print(
            f"  The Atlas proxy is running on http://127.0.0.1:{port}/"
        )
        CONSOLE.print(f"  Log file: {core.log_file(repo)}")
        CONSOLE.print(f"  PID file: {core.pid_file(repo)}")
        if shim_ok:
            CONSOLE.print("\n  To stop the proxy:")
            if core.is_windows():
                CONSOLE.print("    atlas stop")
            else:
                CONSOLE.print(f"    kill $(cat {core.pid_file(repo)})")
            CONSOLE.print("\n  To manage it later, run:  atlas status | atlas stop | atlas start")
        elif os.environ.get("ATLAS_NPM_INSTALL"):
            # npm already put `atlas` on PATH; the shim step was skipped, not
            # failed, so advertise the real command.
            CONSOLE.print("\n  To stop the proxy:  atlas stop")
            CONSOLE.print("  To manage it later: atlas status | atlas stop | atlas start")
        else:
            # Don't advertise a command that isn't on PATH.
            CONSOLE.print("\n  To stop the proxy:")
            if core.is_windows():
                CONSOLE.print(f"    taskkill /PID <pid> /T /F   (pid in {core.pid_file(repo)})")
            else:
                CONSOLE.print(f"    kill $(cat {core.pid_file(repo)})")
            CONSOLE.print(f"\n  CLI not on PATH — invoke it directly:")
            CONSOLE.print(f"    {core.venv_python(repo)} {repo / 'atlas' / 'bin' / 'atlas'} status")
        if dash and dash.get("ok"):
            from . import dashboard_setup as _dash
            cfg = _dash.dashboard_config(repo, core.venv_python(repo))
            CONSOLE.print(
                f"\n  Dashboard: http://{cfg['host']}:{cfg['port']}"
                f"  (log: {_dash.dashboard_log_file(repo)})"
            )
    else:
        CONSOLE.print(f"\n[red]✗ Setup failed.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Check the proxy log: {log}")


def _prompt_password(prompt: str) -> str:
    """Read a password without echoing it.

    getpass falls back to a visible prompt when no TTY is available (some CI
    and container consoles); the wizard is interactive anyway, so warn once.
    """
    import getpass
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        return ""
    except Exception:
        return Prompt.ask(prompt, password=True)


def _dashboard_section(repo: Path, venv_py: Path) -> dict:
    """Optional step: create the admin password and start the dashboard.

    Returns a summary dict for the final table. Never raises — a failure here
    must not fail an otherwise successful proxy install.
    """
    from . import dashboard_setup as dash

    result: dict = {"wanted": False, "ok": False, "detail": "skipped"}

    try:
        if not Confirm.ask("\nStart the management dashboard too?", default=True):
            return result
    except (EOFError, KeyboardInterrupt):
        return result

    result["wanted"] = True

    # ---- Password ----
    try:
        if dash.admin_exists(repo, venv_py):
            CONSOLE.print("[yellow]An admin already exists — keeping it.[/yellow]")
        else:
            CONSOLE.print("\n[cyan]Set the dashboard password.[/cyan]")
            CONSOLE.print("  [dim]Choose any password you like.[/dim]")
            pw1 = _prompt_password("  Password: ")
            if not pw1:
                result["detail"] = "no password entered"
                CONSOLE.print("[red]✘ No password entered — skipping dashboard.[/red]")
                return result
            pw2 = _prompt_password("  Confirm:  ")
            if pw1 != pw2:
                result["detail"] = "passwords did not match"
                CONSOLE.print("[red]✘ Passwords did not match — skipping dashboard.[/red]")
                return result

            sys.path.insert(0, str(repo))
            try:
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
                result["detail"] = msg
                CONSOLE.print(f"[red]✘ {msg}[/red]")
                return result

            ok, msg = dash._create_admin(repo, venv_py, pw1)
            if not ok:
                result["detail"] = msg
                CONSOLE.print(f"[red]✘ Could not create the admin: {msg}[/red]")
                return result
            CONSOLE.print("[green]✓[/green] Admin password set")
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "cancelled"
        return result

    # ---- Start ----
    CONSOLE.print("\n[cyan]Starting dashboard...[/cyan]")
    try:
        ok, msg, pid = dash.start_detached(repo, venv_py)
    except Exception as e:  # never let this break the install
        result["detail"] = f"start failed: {e}"
        CONSOLE.print(f"[red]✘ {result['detail']}[/red]")
        return result

    if not ok:
        result["detail"] = msg
        CONSOLE.print(f"[red]✘ {msg}[/red]")
        return result

    healthy, hmsg = dash.health_check(repo, timeout=25.0)
    result["ok"] = healthy
    result["detail"] = hmsg
    if healthy:
        cfg = dash.dashboard_config(repo, venv_py)
        CONSOLE.print(f"[green]✓[/green] Dashboard up — http://{cfg['host']}:{cfg['port']}")
    else:
        CONSOLE.print(f"[red]✘ Dashboard did not become healthy: {hmsg}[/red]")
        log = dash.dashboard_log_file(repo)
        if log.exists():
            CONSOLE.print(f"[dim]  log: {log}[/dim]")
    return result


def run_wizard(repo: Path, venv_py: Path) -> int:
    """Run the simplified setup flow. Returns 0 on success, 1 on failure."""
    _intro()

    osmod = _os_module()

    # ---- Step 2: Collect keys ----
    keys = _collect_keys(repo)
    if not keys:
        CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                      "without OpenRouter keys.[/red]")
        CONSOLE.print("  Re-run the installer and enter at least one key.")
        return 1

    added, total = _save_keys(repo, keys)
    CONSOLE.print(f"\n[green]✓[/green] Saved {added} new key(s) "
                  f"({total} total) to {core.key_file(repo)}")

    # Write runtime provider config (OpenRouter only)
    core.write_runtime_provider(repo, "openrouter")

    # ---- Step 3: Start proxy with supervisor (stays alive) ----
    CONSOLE.print("\n[cyan]Starting proxy (stays alive after setup)...[/cyan]")
    started_ok, message = _start_and_verify(repo, venv_py, len(keys))

    if not started_ok:
        CONSOLE.print("\n[red]✗ Proxy failed to start.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Log tail: {log.read_text(encoding='utf-8', errors='replace')[-500:]}", markup=False, highlight=False)
        return 1

    # ---- Step 4: Optional CLI shim ----
    # npm installs already register `atlas` globally, so the shim would be a
    # duplicate. GitHub installs never set ATLAS_NPM_INSTALL and still get the
    # prompt.
    shim_ok: bool | None = None
    shim_msg = "skipped"
    if os.environ.get("ATLAS_NPM_INSTALL"):
        shim_msg = "skipped (npm provides the atlas command)"
        CONSOLE.print(f"\n[dim]  CLI already provided by npm — skipping shim.[/dim]")
    else:
        CONSOLE.print("\n[cyan]Optional: install `atlas` CLI?[/cyan]")
        CONSOLE.print("  This lets you run `atlas status`, `atlas stop`, `atlas start` later.")
        if core.is_windows() or Confirm.ask("Install CLI shim?", default=True):
            shim_ok, shim_msg = _install_cli_shim(repo, osmod)
            shim_style = "[green]✓[/green]" if shim_ok else "[red]✘[/red]"
            CONSOLE.print(f"  {shim_style} {shim_msg}")
            # A failed CLI registration is not a failed proxy install. The proxy is
            # already up and verified; report the shim state and let the user decide
            # whether to fix PATH or use the venv python directly.
            if not shim_ok:
                CONSOLE.print("[yellow]The Atlas proxy is running; only the 'atlas' "
                              "convenience command is unavailable.[/yellow]")
                CONSOLE.print(f"[dim]  Invoke the CLI directly: "
                              f"{core.venv_python(repo)} {repo / 'atlas' / 'bin' / 'atlas'}[/dim]")
                if core.is_windows():
                    CONSOLE.print(f"[dim]  Or add {Path.home() / '.local' / 'bin'} to your "
                                  f"user PATH, then open a new shell.[/dim]")
        else:
            CONSOLE.print("[dim]  Skipped; proxy management still works via the runtime "
                          "and the venv python.[/dim]")

    # ---- Step 5: Optional dashboard admin ----
    dash_admin_created = _create_dashboard_admin(repo, venv_py)

    # ---- Step 5b: Optional dashboard ----
    dash_result = _dashboard_section(repo, venv_py) if dash_admin_created else {"wanted": False, "ok": False, "detail": "skipped (no admin)"}

    # ---- Step 6: Summary + exit ----
    _show_summary(repo, added, total, True, message, shim_ok, shim_msg, dash_result)
    _show_exit(repo, True, shim_ok, dash_result)

    return 0


def main() -> int:
    # --help / -h regression guard (used by install.sh / install.ps1 to verify
    # the module entry point is runnable before handing off).
    if "--help" in sys.argv or "-h" in sys.argv:
        print("Atlas Proxy Setup")
        print()
        print("Usage:  python -m setup.wizard")
        print()
        print("Flow: bootstrap -> enter OpenRouter keys -> start proxy -> verify -> exit.")
        print("Run interactively; no arguments required.")
        return 0

    repo = core.repo_root()
    CONSOLE.print(f"[dim]repo: {repo}[/dim]")
    CONSOLE.print(f"[dim]os: {core.detect_os()}[/dim]")

    # ---- Step 1: Bootstrap ----
    try:
        venv_py = core.bootstrap(repo)
    except RuntimeError as e:
        CONSOLE.print(f"[red]✗ Bootstrap failed: {e}[/red]")
        return 1
    CONSOLE.print("[green]✓[/green] Environment ready")

    return run_wizard(repo, venv_py)


if __name__ == "__main__":
    sys.exit(main())
