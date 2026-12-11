"""Simplified Atlas installer wizard.

Flow (one command):
    1. Bootstrap   — detect OS, check Python >= 3.10, create venv, install deps
    2. Provider    — pick Kilo (no key) / OpenRouter / NVIDIA; Kilo gets a
                     free-model picker; keyed providers collect API keys
                     (EOF/non-interactive defaults to Kilo, no keys needed)
    3. Start proxy — launch with a supervisor so it stays alive after exit
    4. Verify      — confirm /health is up and keys are loaded (Kilo: health only)
    5. (Optional)  — install the `atlas` CLI shim for later stop/status
    6. (Optional)  — set the dashboard password and start the dashboard
    7. Exit        — report success, tell user how to stop

Also offers (all optional, all in-wizard): the `atlas` CLI shim, dashboard
admin creation + immediate start, and harness configuration via the shared
`atlas setup <harness>` path. The proxy keeps running after setup finishes.
Cross-platform: Linux, macOS, Windows.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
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
    CONSOLE.print("  [cyan]4[/cyan]  All")
    CONSOLE.print("  [cyan]5[/cyan]  Skip")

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
            # "All": sequential. (Concurrent dispatch was possible after
            # the thread-local journal fix, but signal handlers only
            # install on the main thread and harness output interleaves;
            # sequential is honest and barely slower.)
            for s in targets:
                dispatch([s], auto=True)
        else:
            # dispatch() takes a list (or an argparse namespace) — a bare
            # string resolved to harness=None and printed usage/exit 2, so
            # single-harness picks never configured anything ("All" worked
            # because it passed [s]).
            rc = dispatch([targets[0]])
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
            key = Prompt.ask("OpenRouter API key", default="", password=True).strip()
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


def _prompt_port(label: str, current: int, example: int,
                 other: int | None = None) -> int:
    """Prompt until the user picks a valid, free port (never silent fallback).

    The example is the shipped default, shown as an example only — the
    persisted/current value is the pre-filled answer, so re-running the
    installer keeps a custom port instead of reverting to the default.
    Occupied/invalid input re-prompts with the reason; EOF keeps *current*.
    """
    while True:
        try:
            raw = Prompt.ask(
                f"{label} port (e.g. {example})", default=str(current))
        except (EOFError, KeyboardInterrupt):
            return current
        try:
            port = int(str(raw).strip())
            core.validate_port(port)
        except (TypeError, ValueError):
            CONSOLE.print(f"  [red]Invalid port {raw!r} — enter an integer "
                          f"between 1 and 65535.[/red]")
            continue
        if other is not None and port == other:
            CONSOLE.print(f"  [red]Port {port} is already the other Atlas "
                          f"port — choose a different one.[/red]")
            continue
        if core._can_bind("127.0.0.1", port):
            return port
        CONSOLE.print(f"  [red]Port {port} is occupied — choose another "
                      f"port (or free it and retry).[/red]")


def _ports_section(repo: Path) -> tuple[int, int]:
    """PORTS: ask for proxy + dashboard ports BEFORE anything depends on them.

    Selected values are persisted to .env + ports_state.json immediately,
    so the proxy start, dashboard start, harness picker and every later
    ``atlas`` invocation all read the same effective ports. Re-running the
    installer offers the persisted ports as the current values — a custom
    selection (8000/9000…) is never silently reverted to 8788/8080.
    """
    _section("PORTS")
    CONSOLE.print("Choose the local ports Atlas will use. Press Enter to keep "
                  "the current value.")
    current_proxy = core._env_port(repo, "LISTEN_PORT") or core.PROXY_DEFAULT_PORT
    current_dash = core._env_port(repo, "DASHBOARD_PORT") or core.DASHBOARD_DEFAULT_PORT
    proxy_p = _prompt_port("Proxy", current_proxy, core.PROXY_DEFAULT_PORT,
                           other=current_dash)
    dash_p = _prompt_port("Dashboard", current_dash, core.DASHBOARD_DEFAULT_PORT,
                          other=proxy_p)
    # Persist BEFORE starting/configuring anything that depends on them.
    core.persist_port(repo, "LISTEN_PORT", proxy_p)
    core.persist_port(repo, "DASHBOARD_PORT", dash_p)
    CONSOLE.print(f"  [green]✓[/green] Proxy port:    [bold]{proxy_p}[/bold] "
                  f"(http://127.0.0.1:{proxy_p}/v1)")
    CONSOLE.print(f"  [green]✓[/green] Dashboard port: [bold]{dash_p}[/bold] "
                  f"(http://127.0.0.1:{dash_p})")
    return proxy_p, dash_p


def _save_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    """Save keys, return (newly_added, total_on_disk)."""
    target = core.key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _os_module():
    """The unified OS-install module (delegates to core._os_module)."""
    return core._os_module()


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


_PROVIDER_CHOICES = [
    ("1", "Kilo — Free models, no API key", "kilo"),
    ("2", "OpenRouter — Free and paid models, API keys", "openrouter"),
    ("3", "NVIDIA — Free models, NVIDIA API keys", "nvidia"),
]
_KILO_DEFAULT_MODEL = "kilo-auto/free"


def _pick_provider() -> str:
    """Provider picker (first credential step). EOF/non-TTY → kilo.

    Non-interactive installs cannot enter API keys, so the approved
    default is Kilo (option A): the install completes with no keys.
    Interactive behaviour is unchanged — the picker is offered first and
    Enter keeps the Kilo default.
    """
    _section("PROVIDER")
    CONSOLE.print("Choose how Atlas connects to AI models. You can change "
                  "the provider and model later using [bold]atlas switch[/bold].")
    for num, label, _slug in _PROVIDER_CHOICES:
        CONSOLE.print(f"  [cyan]{num}[/cyan]  {label}")
    try:
        choice = Prompt.ask("Selection", choices=["1", "2", "3"], default="1")
    except (EOFError, KeyboardInterrupt):
        CONSOLE.print("  [dim]No selection (EOF) — defaulting to Kilo "
                      "(no API key).[/dim]")
        return "kilo"
    slug = next((s for n, _l, s in _PROVIDER_CHOICES if n == choice), "kilo")
    return slug


def _kilo_models(repo: Path) -> list:
    """Dynamic Kilo free-tier catalogue for the model picker.

    Uses the CLI's own discovery (atlas/bin/models.kilo_models) so the
    wizard and `atlas switch` show the identical free-only list. Any
    failure (offline, timeout) returns [] — the picker then offers the
    alias default instead of blocking the install.
    """
    import asyncio as _asyncio
    sys.path.insert(0, str(repo / "atlas"))
    try:
        from bin.models import kilo_models  # noqa: WPS433
        return _asyncio.run(kilo_models(repo, free_only=True))
    except Exception:
        return []
    finally:
        try:
            sys.path.remove(str(repo / "atlas"))
        except ValueError:
            pass


def _pick_kilo_model(repo: Path) -> str:
    """Second screen after Kilo: pick the model (dynamic, free-only).

    Same numbered-list presentation as `atlas switch`. EOF/failure →
    the verified free-tier alias default; never blocks installation.
    """
    _section("KILO MODEL")
    models = _kilo_models(repo)
    if not models:
        CONSOLE.print("  [dim]Could not fetch the Kilo catalogue — using "
                      f"{_KILO_DEFAULT_MODEL} (free auto-routing).[/dim]")
        return _KILO_DEFAULT_MODEL
    CONSOLE.print(f"  {len(models)} free models available anonymously:")
    for i, m in enumerate(models, start=1):
        ctx = f" {m.context_length // 1000}k ctx" if m.context_length >= 1000 else ""
        CONSOLE.print(f"  [cyan]{i}[/cyan]  {m.id}{ctx}")
    CONSOLE.print(f"  [cyan]0[/cyan]  {_KILO_DEFAULT_MODEL} (auto-routing, recommended)")
    try:
        raw = Prompt.ask("Selection (0 for auto-routing)", default="0").strip()
    except (EOFError, KeyboardInterrupt):
        return _KILO_DEFAULT_MODEL
    if raw == "0" or not raw:
        return _KILO_DEFAULT_MODEL
    if raw.isdigit():
        n = int(raw)
        if 1 <= n <= len(models):
            return models[n - 1].id
    # id / substring match, switch-style
    low = raw.lower()
    for m in models:
        if m.id.lower() == low or low in m.id.lower():
            return m.id
    CONSOLE.print(f"  [yellow]Unknown selection {raw!r} — using "
                  f"{_KILO_DEFAULT_MODEL}.[/yellow]")
    return _KILO_DEFAULT_MODEL


def _collect_nv_keys(repo: Path) -> list[str]:
    """Prompt for NVIDIA API key(s); saved to nvda_data/keys.txt.

    Mirrors _collect_keys (existing-kept, add-another loop, prefix hint).
    EOF with nothing collected aborts the NVIDIA branch (caller falls
    back to Kilo rather than starting a keyed provider with no keys).
    """
    target = core.nv_key_file(repo)
    existing = core.read_keys(target)
    _section("NVIDIA KEYS")
    if existing:
        CONSOLE.print(f"  [dim]{len(existing)} key(s) already saved in {target}[/dim]")
        try:
            if not Confirm.ask("Add more keys?", default=False):
                return existing
        except (EOFError, KeyboardInterrupt):
            return existing
    keys = list(existing)
    while True:
        try:
            key = Prompt.ask("NVIDIA API key", default="", password=True).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("nvapi-"):
            CONSOLE.print(
                "  [yellow]⚠ warning: does not look like an NVIDIA key "
                "(expected 'nvapi-' prefix) — saving anyway[/yellow]"
            )
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_nv_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.nv_key_file(repo)
    added = core.append_keys(target, keys)
    total = len(core.read_keys(target))
    return added, total


def _verify_selected(repo: Path, provider: str, expected_keys: int,
                     key_path: Path | None) -> tuple[bool, str]:
    """Health + (for keyed providers) key-presence verification.

    Kilo needs no key: health (+ provider sanity via /health keyless flag
    when present) is the whole check.
    """
    healthy, hmsg = core.health_check(repo, timeout=15.0)
    if not healthy:
        return False, f"proxy not healthy: {hmsg}"
    port = core.proxy_port(repo)
    if provider == "kilo":
        return True, (f"healthy on 127.0.0.1:{port} — Kilo needs no API key "
                      f"(free tier, 200 req/hour/IP)")
    if key_path is not None:
        actual = core.read_keys(key_path)
        if len(actual) < expected_keys:
            return False, (f"expected {expected_keys} key(s) in {key_path}, "
                           f"found {len(actual)}")
        return True, (f"healthy on 127.0.0.1:{port} with {len(actual)} key(s)")
    return True, f"healthy on 127.0.0.1:{port}"


def _start_and_verify_selected(repo: Path, venv_py: Path, provider: str,
                               expected_keys: int,
                               key_path: Path | None) -> tuple[bool, str]:
    osmod = _os_module()
    ok, msg = _start_with_supervisor(repo, osmod)
    if not ok:
        return False, msg
    ok, vmsg = _verify_selected(repo, provider, expected_keys, key_path)
    if not ok:
        return False, vmsg
    return True, vmsg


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


def _show_exit(repo: Path, started_ok: bool,
               shim_ok: bool | None = None,
               dash: dict | None = None) -> None:
    if started_ok:
        CONSOLE.print()
        _complete()
    else:
        CONSOLE.print("\n[red]✗ Setup failed.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Check the proxy log: {log}")


def _prompt_password(prompt: str) -> str:
    """Read a secret with echo disabled where the terminal allows it.

    The previous visible-echo behaviour shoulder-surfed API keys and
    the dashboard password into terminal scrollback/logs. On a real
    TTY we now use getpass (no echo); piped stdin in tests falls back
    to a plain read (no terminal to hide from). Prompt.ask(password=True)
    renders as dots/other where supported and never echoes the value.
    """
    try:
        return Prompt.ask(prompt, default="", password=True)
    except (EOFError, KeyboardInterrupt):
        return ""


def _dashboard_section(repo: Path, venv_py: Path) -> dict:
    """Dashboard onboarding, entirely inside the wizard (owner decision 3).

    Flow: ask whether to configure the dashboard now -> (if no admin yet)
    create the password via the single ``dashboard_setup.ensure_admin``
    path -> ask whether to start it immediately -> start it. Never
    raises — a failure here must not fail a successful proxy install.
    """
    from . import dashboard_setup as dash

    result: dict = {"wanted": False, "ok": False, "detail": "skipped"}

    try:
        if not Confirm.ask("\nConfigure the dashboard now?", default=True):
            result["detail"] = "declined"
            return result
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "cancelled"
        return result
    result["wanted"] = True

    # ---- Admin (single creation path) ----
    try:
        ok, msg = dash.ensure_admin(repo, venv_py, _prompt_password)
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "cancelled"
        return result
    except Exception as e:  # never let dashboard setup break the install
        result["detail"] = f"admin setup failed: {e}"
        CONSOLE.print(f"[red]✘ {result['detail']}[/red]")
        return result
    if not ok:
        result["detail"] = msg
        CONSOLE.print(f"[red]✘ Could not set up the dashboard admin: {msg}[/red]")
        return result
    if msg == "already exists":
        CONSOLE.print("[yellow]A dashboard admin already exists — keeping it.[/yellow]")
    else:
        CONSOLE.print("[green]✓[/green] Admin account created")

    # ---- Start now? ----
    try:
        if not Confirm.ask("Start the dashboard now?", default=True):
            cfg = dash.dashboard_config(repo, venv_py)
            result["detail"] = "configured, not started"
            CONSOLE.print(f"[dim]Start it anytime with: atlas dashboard start "
                          f"(http://{cfg['host']}:{cfg['port']})[/dim]")
            return result
    except (EOFError, KeyboardInterrupt):
        result["detail"] = "configured, not started"
        return result

    try:
        ok, msg, pid = dash.start_detached(repo, venv_py)
    except Exception as e:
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
    # PORTS first: the user's selection is persisted before the proxy,
    # dashboard or any harness is configured to depend on it.
    proxy_p, dash_p = _ports_section(repo)

    _intro(proxy_p, dash_p)

    osmod = _os_module()

    # ---- Step 2: Provider + credentials ----
    # Provider picker FIRST. EOF/non-interactive → Kilo (approved option A)
    # so keyless installs complete without API keys. Interactive users
    # keep the full choice; OpenRouter/NVIDIA collect keys as before.
    provider = _pick_provider()
    selected_model = ""
    expected_keys = 0
    key_path: Path | None = None
    if provider == "kilo":
        selected_model = _pick_kilo_model(repo)
        CONSOLE.print(f"  [green]✓ Kilo selected[/green] — model "
                      f"[bold]{selected_model}[/bold], no API key needed.")
    elif provider == "nvidia":
        nv_keys = _collect_nv_keys(repo)
        if not nv_keys:
            CONSOLE.print("\n[yellow]No NVIDIA key entered — falling back to "
                          "Kilo (no API key).[/yellow]")
            provider = "kilo"
            selected_model = _pick_kilo_model(repo)
        else:
            _added, _total = _save_nv_keys(repo, nv_keys)
            CONSOLE.print(f"  [dim]Add more keys anytime: {core.nv_key_file(repo)}[/dim]")
            expected_keys = len(nv_keys)
            key_path = core.nv_key_file(repo)
    else:  # openrouter
        keys = _collect_keys(repo)
        if not keys:
            CONSOLE.print("\n[red]✘ No keys provided — cannot start the proxy "
                          "without OpenRouter keys.[/red]")
            CONSOLE.print("  Re-run the installer and enter at least one key.")
            return 1
        _added, _total = _save_keys(repo, keys)
        CONSOLE.print(f"  [dim]Add more keys anytime: {core.key_file(repo)}[/dim]")
        expected_keys = len(keys)
        key_path = core.key_file(repo)

    # Write runtime provider config (provider + model together)
    core.write_runtime_provider(repo, provider, selected_model)

    # ---- Step 3: Start proxy with supervisor (stays alive) ----
    _section("STARTING ATLAS")
    started_ok, message = _start_and_verify_selected(
        repo, venv_py, provider, expected_keys, key_path)

    if not started_ok:
        CONSOLE.print("\n[red]✗ Proxy failed to start.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Log tail: {log.read_text(encoding='utf-8', errors='replace')[-500:]}", markup=False, highlight=False)
        return 1

    CONSOLE.print("  [green]✓[/green] Proxy running")
    CONSOLE.print("  [green]✓[/green] Connection healthy")
    if provider == "kilo":
        CONSOLE.print("  [green]✓[/green] Kilo free tier active — no API key "
                      "loaded (200 req/hour/IP anonymous allowance)")
    else:
        CONSOLE.print(f"  [green]✓[/green] {expected_keys} API key loaded")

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

    # ---- Step 5: Optional dashboard (onboarding lives entirely here) ----
    _section("DASHBOARD")
    dash_result = _dashboard_section(repo, venv_py)

    # ---- Step 5c: Optional CLI harness picker ----
    _cli_picker_section(repo, venv_py)

    # ---- Step 6: Summary + exit (actual selected ports, always shown) ----
    _section("SUMMARY")
    CONSOLE.print(f"  Proxy:     http://127.0.0.1:{core.proxy_port(repo)} "
                  f"(LISTEN_PORT)")
    CONSOLE.print(f"  Dashboard: http://127.0.0.1:{core.dashboard_port(repo)} "
                  f"(DASHBOARD_PORT)")
    CONSOLE.print("  Change anytime: atlas ports proxy <port> / "
                  "atlas ports dashboard <port>")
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
        print("Flow: bootstrap -> choose provider (Kilo/OpenRouter/NVIDIA) -> "
              "start proxy -> verify -> exit.")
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
