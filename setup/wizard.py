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

def _make_console() -> Console:
    """Console honouring FORCE_COLOR/CLICOLOR_FORCE (and NO_COLOR) like the main CLI."""
    if os.environ.get("NO_COLOR"):
        return Console(highlight=False)
    forced = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") \
        or os.environ.get("ATLAS_FORCE_COLOR")
    if forced and forced != "0":
        return Console(force_terminal=True, highlight=False)
    return Console(highlight=False)


CONSOLE = _make_console()


def _panel(body: str) -> None:
    """Print a bordered panel sized to its content, text centred inside.

    ``expand=False`` makes the box hug the widest line (plus padding) instead
    of filling the terminal width. Text.justify centres shorter lines within
    that content width; rich handles Unicode width and narrow terminals.
    """
    text = Text.from_markup(body)
    text.justify = "center"
    CONSOLE.print(Panel(text, border_style="cyan", padding=(1, 4),
                        expand=False))


def _intro(proxy_port: int = 8788, dash_port: int = 8080) -> None:
    body = (
        "[bold]ATLAS PROXY[/bold]\n\n"
        "One proxy. Any AI coding agent.\n"
        "Connect your tools and start building.\n\n"
        f"Proxy     localhost:{proxy_port}\n"
        f"Dashboard localhost:{dash_port}"
    )
    _panel(body)


def _complete() -> None:
    body = (
        "[bold]✓ SETUP COMPLETE[/bold]\n\n"
        "Atlas is ready to use.\n\n"
        "Run atlas -h for available commands."
    )
    _panel(body)


def _section(title: str) -> None:
    CONSOLE.print(f"\n[bold cyan]{title}[/bold cyan]")
    CONSOLE.print("[dim]" + "─" * 60 + "[/dim]")


# Harness ids the picker offers, in display order. The value is the argument
# passed to the SAME `atlas setup <harness>` entry point the CLI uses, so any
# future change to a harness install automatically applies here too.
_CLI_PICKER = [
    ("1", "Claude Code", "claude"),
    ("2", "Codex", "codex"),
    ("3", "Hermes", "hermes"),
]


def _cli_picker_section(repo: Path, venv_py: Path) -> None:
    """Offer to configure a coding harness via the shared `atlas setup` path.

    Runs the real harness dispatch in-process (the exact code `atlas setup
    <harness>` runs) so harness installs stay in one place. The chosen setup's
    own output is shown; any failure is a warning, never a failed install.
    Skipping (or a non-TTY / EOF) leaves the rest of the install untouched.
    """
    _section("CLI PICKER")
    CONSOLE.print("Atlas can automatically configure your preferred coding agent.")
    CONSOLE.print("[dim]Choose one to set up now, or skip and configure it later "
                  "using atlas setup {harness}.[/dim]")
    for num, label, _slug in _CLI_PICKER:
        CONSOLE.print(f"  [cyan]{num}[/cyan]  {label}")
    CONSOLE.print(f"  [cyan]4[/cyan]  All")
    CONSOLE.print(f"  [cyan]5[/cyan]  Skip")

    try:
        choice = Prompt.ask("Selection", choices=["1", "2", "3", "4", "5"], default="5")
    except (EOFError, KeyboardInterrupt):
        return
    if choice == "5":
        return

    if choice == "4":
        targets = [s for _n, _l, s in _CLI_PICKER]
        auto = True
    else:
        slug = next((s for n, _l, s in _CLI_PICKER if n == choice), None)
        targets = [slug] if slug else []
        auto = False
    if not targets:
        return

    # Invoke the SAME entry point as the `atlas setup <harness>` command.
    sys.path.insert(0, str(repo / "atlas" / "bin"))
    try:
        from harness import dispatch  # noqa: WPS433
        if auto:
            # "All": no prompts, run concurrently to finish fast.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                list(ex.map(lambda s: dispatch([s], auto=True), targets))
        else:
            rc = dispatch(targets[0])
            if rc != 0:
                CONSOLE.print(f"[yellow]⚠ {targets[0]} setup did not complete cleanly "
                              f"(exit {rc}); continuing.[/yellow]")
    except Exception as e:  # never fail the install on a harness problem
        CONSOLE.print(f"[yellow]⚠ harness setup skipped: {e}[/yellow]")
    finally:
        try:
            sys.path.remove(str(repo / "atlas" / "bin"))
        except ValueError:
            pass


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

    def _read_password(prompt: str) -> str:
        """Read a line of input (visible — the wizard is a one-shot local setup
        and hidden input confused users)."""
        return Prompt.ask(prompt, default="")

    pw1 = _read_password("Set dashboard password: ")
    if not pw1:
        CONSOLE.print("[red]No password entered — skipping dashboard admin.[/red]")
        return False

    pw2 = _read_password("Confirm password: ")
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

    CONSOLE.print("[green]✓[/green] Dashboard account created")
    return True


def _collect_keys(repo: Path) -> list[str]:
    """Prompt the user for OpenRouter API keys. Returns the full key list.

    At least one key is required. After each saved key the user is asked
    whether to add another, rather than being re-prompted unconditionally.
    """
    target = core.key_file(repo)
    existing = core.read_keys(target)

    _section("API KEYS")
    if existing:
        CONSOLE.print(
            f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]"
        )
        if not Confirm.ask("Add more keys?", default=False):
            return existing

    keys = list(existing)
    while True:
        while True:
            key = Prompt.ask("OpenRouter API key", default="").strip()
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
            CONSOLE.print("  [green]✓ Key saved[/green]")
            if not Confirm.ask("Add another API key?", default=False):
                break

        # A blank key with nothing collected yet means the user must try again.
        if keys:
            break
        CONSOLE.print("  [red]At least one API key is required.[/red]")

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


def _start_with_supervisor(repo: Path, osmod, quiet_stdout=None) -> tuple[bool, str]:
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

    ok, vmsg = _verify(repo, expected_keys)
    if not ok:
        return False, vmsg

    return True, vmsg


def _show_summary(repo: Path, added: int, total: int,
                  started_ok: bool, message: str,
                  shim_ok: bool | None = None,
                  shim_msg: str = "",
                  dash: dict | None = None) -> None:
    # Lightweight final summary — the step-by-step detail is already printed
    # inline during the run, so this is just a compact confirmation block.
    return


def _show_exit(repo: Path, started_ok: bool,
               shim_ok: bool | None = None,
               dash: dict | None = None) -> None:
    if started_ok:
        CONSOLE.print()
        _complete()
    else:
        CONSOLE.print(f"\n[red]✗ Setup failed.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Check the proxy log: {log}")


def _prompt_password(prompt: str) -> str:
    """Read a line of input (visible). The wizard is a one-shot local setup;
    hidden sudo-style input confused users, so the value is shown as typed."""
    try:
        return Prompt.ask(prompt, default="")
    except (EOFError, KeyboardInterrupt):
        return ""


def _dashboard_section(repo: Path, venv_py: Path) -> dict:
    """Optional step: create the admin password and start the dashboard.

    Returns a summary dict for the final table. Never raises — a failure here
    must not fail an otherwise successful proxy install.
    """
    from . import dashboard_setup as dash

    result: dict = {"wanted": False, "ok": False, "detail": "skipped"}

    try:
        if not Confirm.ask("\nStart dashboard?", default=True):
            return result
    except (EOFError, KeyboardInterrupt):
        return result

    result["wanted"] = True

    # ---- Password ----
    try:
        if dash.admin_exists(repo, venv_py):
            CONSOLE.print("[yellow]An admin already exists — keeping it.[/yellow]")
        else:
            pw1 = _prompt_password("Set dashboard password: ")
            if not pw1:
                result["detail"] = "no password entered"
                CONSOLE.print("[red]✘ No password entered — skipping dashboard.[/red]")
                return result
            pw2 = _prompt_password("Confirm password: ")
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
            CONSOLE.print("[green]✓[/green] Admin account created")
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "cancelled"
        return result

    # ---- Start ----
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
    # Pick bindable ports up front so the banner and every component agree.
    proxy_p, proxy_changed = core.ensure_proxy_port(repo, 8788)
    dash_p, dash_changed = core.ensure_dashboard_port(repo, 8080)
    if proxy_changed:
        CONSOLE.print(f"[dim]Port 8788 is occupied. Using port {proxy_p} instead.[/dim]")
    if dash_changed:
        CONSOLE.print(f"[dim]Port 8080 is occupied. Using port {dash_p} instead.[/dim]")

    _intro(proxy_p, dash_p)

    osmod = _os_module()

    # ---- Step 2: Collect keys ----
    keys = _collect_keys(repo)
    if not keys:
        CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                      "without OpenRouter keys.[/red]")
        CONSOLE.print("  Re-run the installer and enter at least one key.")
        return 1

    added, total = _save_keys(repo, keys)
    CONSOLE.print(f"  [dim]Add more keys anytime: {core.key_file(repo)}[/dim]")

    # Write runtime provider config (OpenRouter only)
    core.write_runtime_provider(repo, "openrouter")

    # ---- Step 3: Start proxy with supervisor (stays alive) ----
    _section("STARTING ATLAS")
    started_ok, message = _start_and_verify(repo, venv_py, len(keys))

    if not started_ok:
        CONSOLE.print("\n[red]✗ Proxy failed to start.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Log tail: {log.read_text(encoding='utf-8', errors='replace')[-500:]}", markup=False, highlight=False)
        return 1

    CONSOLE.print(f"  [green]✓[/green] Proxy running")
    CONSOLE.print(f"  [green]✓[/green] Connection healthy")
    CONSOLE.print(f"  [green]✓[/green] {total} API key loaded")

    # ---- Step 4: Optional CLI shim ----
    # npm installs already register `atlas` globally, so the shim would be a
    # duplicate. GitHub installs never set ATLAS_NPM_INSTALL and still get the
    # prompt.
    shim_ok: bool | None = None
    shim_msg = "skipped"
    if os.environ.get("ATLAS_NPM_INSTALL"):
        shim_msg = "skipped (npm provides the atlas command)"
    else:
        _section("CLI")
        if core.is_windows() or Confirm.ask("Install Atlas CLI?", default=True):
            shim_ok, shim_msg = _install_cli_shim(repo, osmod)
            shim_style = "[green]✓[/green]" if shim_ok else "[red]✘[/red]"
            CONSOLE.print(f"  {shim_style} CLI installed" if shim_ok else f"  {shim_style} {shim_msg}")
            if not shim_ok:
                CONSOLE.print("[yellow]The Atlas proxy is running; only the 'atlas' "
                              "convenience command is unavailable.[/yellow]")
                CONSOLE.print(f"[dim]  Invoke the CLI directly: "
                              f"{core.venv_python(repo)} {repo / 'atlas' / 'bin' / 'atlas'}[/dim]")

    # ---- Step 5: Optional dashboard admin ----
    _section("DASHBOARD")
    dash_admin_created = _create_dashboard_admin(repo, venv_py)

    # ---- Step 5b: Optional dashboard ----
    dash_result = _dashboard_section(repo, venv_py) if dash_admin_created else {"wanted": False, "ok": False, "detail": "skipped (no admin)"}

    # ---- Step 5c: Optional CLI harness picker ----
    _cli_picker_section(repo, venv_py)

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

    # ---- Step 1: Bootstrap ----
    CONSOLE.print(f"[dim]→ Python {sys.version_info.major}.{sys.version_info.minor}[/dim]")
    CONSOLE.print("[dim]→ Preparing environment[/dim]")
    try:
        venv_py = core.bootstrap(repo)
    except RuntimeError as e:
        CONSOLE.print(f"[red]✗ Bootstrap failed: {e}[/red]")
        return 1
    CONSOLE.print("[green]✓ Dependencies installed[/green]")

    return run_wizard(repo, venv_py)


if __name__ == "__main__":
    sys.exit(main())
