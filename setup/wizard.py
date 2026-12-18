"""Simplified Atlas installer wizard.

Flow (one command):
    1. Bootstrap   — detect OS, check Python >= 3.10, create venv, install deps
    2. Provider    — pick Kilo (no key) / OpenRouter / NVIDIA / OpenCode;
                     Kilo and OpenCode get free-model pickers (OpenCode
                     also offers an optional Console key — blank means
                     the anonymous free tier); keyed providers collect
                     API keys
                     (EOF/non-interactive defaults to Kilo, no keys needed)
    3. Start proxy — launch with a supervisor so it stays alive after exit
    4. Verify      — confirm /health is up and keys are loaded (Kilo: health only)
    5. (Optional)  — ensure the `atlas` CLI shim (install or update, never asked)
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


def _intro() -> None:
    """Brand panel — the first thing shown, before any questions.

    Port numbers are deliberately not in the panel: they don't exist yet
    at this point. The network section below confirms the chosen values,
    and the final summary always shows the final ports.
    """
    body = (
        "[bold]ATLAS[/bold]\n\n"
        "One proxy. Any coding agent."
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

# Verified per-agent test commands, sourced from the harness adapters
# themselves (atlas/bin/harness/*/verify_cmd) so the final summary can
# never drift from what dispatch prints. Fallback mirrors the adapters'
# current values if the package cannot be imported (offline/minimal env).
_TEST_CMDS_FALLBACK = {
    "claude": 'claude -p "say Claude Code configured and working"',
    "codex": 'codex exec "working"',
    "hermes": 'hermes -z "say Hermes configured and working"',
}


def _harness_test_cmd(slug: str) -> str:
    """The adapter's own verify_cmd for *slug*, or the mirrored fallback."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "atlas" / "bin"))
        try:
            from harness.core import _load_adapter  # noqa: WPS433
            cmd = getattr(_load_adapter(slug), "verify_cmd", "") or ""
            if cmd:
                return cmd
        finally:
            try:
                sys.path.remove(str(Path(__file__).resolve().parent.parent / "atlas" / "bin"))
            except ValueError:
                pass
    except Exception:
        pass
    return _TEST_CMDS_FALLBACK.get(slug, "")


def _configured_label(slug: str) -> str:
    return next((label for _n, label, s in _CLI_PICKER if s == slug), slug.title())


def _effective_model_label(repo: Path, provider: str, selected: str) -> str:
    """The model the running proxy will actually serve after this install.

    Wizard picks are persisted by write_runtime_provider(); a keyed
    provider with no explicit pick resolves through the proxy's own
    registry defaults, so read the persisted file the proxy itself reads.
    """
    if selected:
        return selected
    try:
        import json as _json
        rp = core.runtime_provider_file(repo)
        if rp.exists():
            data = _json.loads(rp.read_text(encoding="utf-8", errors="replace"))
            if str(data.get("provider") or "").lower() == provider:
                model = str(data.get("model") or "").strip()
                if model:
                    return model
    except Exception:
        pass
    return ""


def _final_summary(repo: Path, *, provider: str, model: str,
                   proxy_p: int, dash_p: int,
                   configured_agents: list[str]) -> None:
    """Final installation output in the intro's panel style.

    One bordered box (same cyan Panel the ATLAS brand uses): ready line,
    endpoints, provider/model, configured agents + their test commands,
    and GET STARTED commands. Actual configured ports, no repeated
    branding, no second completion panel.
    """
    lines = [
        "[green]✓ Atlas is ready.[/green]",
        "",
        f"Proxy       http://127.0.0.1:{proxy_p}",
        f"Dashboard   http://127.0.0.1:{dash_p}",
    ]
    prov_label = {"kilo": "Kilo", "openrouter": "OpenRouter",
                  "nvidia": "NVIDIA", "opencode": "OpenCode"}.get(
                      provider, provider.title())
    lines.append(f"Provider    {prov_label}")
    if model:
        lines.append(f"Model       {model}")
    if configured_agents:
        names = ", ".join(_configured_label(s) for s in configured_agents)
        lines.append(f"Agents      {names}")
        lines.append("[dim]Test with:[/dim]")
        for slug in configured_agents:
            cmd = _harness_test_cmd(slug)
            if cmd:
                lines.append(f"  {cmd}")
    lines += [
        "",
        "[bold]GET STARTED[/bold]",
        "atlas              Launch Atlas",
        "atlas dashboard    Open dashboard",
        "atlas status       Check status",
        "atlas switch       Change provider or model",
        "atlas setup        Configure a coding agent",
    ]
    CONSOLE.print()
    _panel("\n".join(lines))


def _cli_picker_section(repo: Path, venv_py: Path) -> list[str]:
    """Offer to configure a coding harness via the shared `atlas setup` path.

    Runs the real harness dispatch in-process (the exact code `atlas setup
    <harness>` runs) so harness installs stay in one place. The chosen setup's
    own output is shown; any failure is a warning, never a failed install.
    Skipping (or a non-TTY / EOF) leaves the rest of the install untouched.

    Returns the slugs actually configured (verified or already-configured),
    so the final summary can list exactly those agents and their test
    commands — never agents the user did not configure.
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
        return []
    if choice == "5":
        return []

    if choice == "4":
        targets = [s for _n, _l, s in _CLI_PICKER]
        auto = True
    else:
        slug = next((s for n, _l, s in _CLI_PICKER if n == choice), None)
        targets = [slug] if slug else []
        auto = False
    if not targets:
        return []

    # Invoke the SAME entry point as the `atlas setup <harness>` command.
    configured: list[str] = []
    sys.path.insert(0, str(repo / "atlas" / "bin"))
    try:
        from harness import dispatch  # noqa: WPS433
        if auto:
            # "All": sequential. (Concurrent dispatch was possible after
            # the thread-local journal fix, but signal handlers only
            # install on the main thread and harness output interleaves;
            # sequential is honest and barely slower.)
            for s in targets:
                rc = dispatch([s], auto=True)
                if rc == 0:
                    configured.append(s)
        else:
            # dispatch() takes a list (or an argparse namespace) — a bare
            # string resolved to harness=None and printed usage/exit 2, so
            # single-harness picks never configured anything ("All" worked
            # because it passed [s]).
            rc = dispatch([targets[0]])
            if rc == 0:
                configured.append(targets[0])
            else:
                CONSOLE.print(f"[yellow]⚠ {targets[0]} setup did not complete cleanly "
                              f"(exit {rc}); continuing.[/yellow]")
    except Exception as e:  # never fail the install on a harness problem
        CONSOLE.print(f"[yellow]⚠ harness setup skipped: {e}[/yellow]")
    finally:
        try:
            sys.path.remove(str(repo / "atlas" / "bin"))
        except ValueError:
            pass
    return configured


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
    """NETWORK CONFIG: ask for proxy + dashboard ports BEFORE anything
    depends on them.

    Selected values are persisted to .env + ports_state.json immediately,
    so the proxy start, dashboard start, harness picker and every later
    ``atlas`` invocation all read the same effective ports. Re-running the
    installer offers the persisted ports as the current values — a custom
    selection (8000/9000…) is never silently reverted to 8788/8080.
    """
    _section("NETWORK CONFIG")
    CONSOLE.print("Press Enter to keep the current value.")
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
    ("4", "OpenCode — opencode.ai Zen free models (anonymous tier)", "opencode"),
]
_KILO_DEFAULT_MODEL = "kilo-auto/free"
_OPENCODE_DEFAULT_MODEL = "deepseek-v4.1-flash-free"  # fallback only — see _opencode_default_model()


def _opencode_default_model(repo: Path) -> str:
    """Registry default for OpenCode (single source of truth).

    Reads proxy/providers.py's opencode row (env ATLAS_OPENCODE_MODEL or
    its compiled default) so the wizard picker, `atlas switch`, and the
    running proxy can never disagree on the fallback model. Any import
    failure falls back to the verified constant above.
    """
    try:
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        from proxy.providers import build_providers  # noqa: WPS433

        model = build_providers(str(core.data_dir(repo)))["opencode"].default_model
        if model.lower().startswith("opencode/"):
            model = model.split("/", 1)[1].strip()
        return model or _OPENCODE_DEFAULT_MODEL
    except Exception:
        return _OPENCODE_DEFAULT_MODEL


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
        choice = Prompt.ask("Selection", choices=["1", "2", "3", "4"], default="1")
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


def _opencode_models(repo: Path) -> list:
    """Dynamic OpenCode Zen free catalogue for the model picker.

    Uses the CLI's own discovery (atlas/bin/models.opencode_models) so
    the wizard and `atlas switch` show the identical free-only list.
    Any failure returns [] — the picker falls back to the default.
    """
    import asyncio as _asyncio
    sys.path.insert(0, str(repo / "atlas"))
    try:
        from bin.models import opencode_models  # noqa: WPS433
        return _asyncio.run(opencode_models(repo, free_only=True))
    except Exception:
        return []
    finally:
        try:
            sys.path.remove(str(repo / "atlas"))
        except ValueError:
            pass


def _pick_opencode_model(repo: Path) -> str:
    """Second screen after OpenCode: pick the model (dynamic, free-only).

    Same numbered-list presentation as `atlas switch`. EOF/failure →
    the registry default; never blocks installation.
    """
    _OPENCODE_DEFAULT_MODEL = _opencode_default_model(repo)  # local shadow of the fallback constant
    _section("OPENCODE MODEL")
    models = _opencode_models(repo)
    if not models:
        CONSOLE.print("  [dim]Could not fetch the OpenCode catalogue — using "
                      f"{_OPENCODE_DEFAULT_MODEL}.[/dim]")
        return _OPENCODE_DEFAULT_MODEL
    CONSOLE.print(f"  {len(models)} free models available anonymously:")
    for i, m in enumerate(models, start=1):
        ctx = f" {m.context_length // 1000}k ctx" if m.context_length >= 1000 else ""
        CONSOLE.print(f"  [cyan]{i}[/cyan]  {m.id}{ctx}")
    CONSOLE.print(f"  [cyan]0[/cyan]  {_OPENCODE_DEFAULT_MODEL} (recommended)")
    try:
        raw = Prompt.ask("Selection (0 for default)", default="0").strip()
    except (EOFError, KeyboardInterrupt):
        return _OPENCODE_DEFAULT_MODEL
    if raw == "0" or not raw:
        return _OPENCODE_DEFAULT_MODEL
    if raw.isdigit():
        n = int(raw)
        if 1 <= n <= len(models):
            return models[n - 1].id
    low = raw.lower()
    for m in models:
        if m.id.lower() == low or low in m.id.lower():
            return m.id
    CONSOLE.print(f"  [yellow]Unknown selection {raw!r} — using "
                  f"{_OPENCODE_DEFAULT_MODEL}.[/yellow]")
    return _OPENCODE_DEFAULT_MODEL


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


def _collect_opencode_keys(repo: Path) -> list[str]:
    """Prompt for OPTIONAL OpenCode Console API key(s); blank = anonymous.

    Unlike NVIDIA, an empty result is a valid selection: the Zen free
    tier runs on the anonymous "public" key with no key file at all.
    A real Console key (oc_sk_…) unlocks paid/Go models and replaces
    the anonymous default in the proxy key pool. EOF also = anonymous.
    """
    target = core.opencode_key_file(repo)
    existing = core.read_keys(target)
    _section("OPENCODE KEY (OPTIONAL)")
    CONSOLE.print("  [dim]Leave blank for the anonymous Zen free tier — no key needed.[/dim]")
    CONSOLE.print("  [dim]An OpenCode Console key (oc_sk_…) unlocks paid/Go models.[/dim]")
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
            key = Prompt.ask(
                "OpenCode Console API key (blank = anonymous free tier)",
                default="", password=True,
            ).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            break
        if key in keys:
            CONSOLE.print("  [yellow]already saved[/yellow]")
            continue
        if not key.startswith("oc_sk_"):
            CONSOLE.print(
                "  [yellow]⚠ warning: does not look like an OpenCode Console "
                "key (expected 'oc_sk_' prefix) — saving anyway[/yellow]"
            )
        keys.append(key)
        CONSOLE.print("  [green]✓ Key saved[/green]")
        try:
            if not Confirm.ask("Add another API key?", default=False):
                break
        except (EOFError, KeyboardInterrupt):
            break
    return keys


def _save_opencode_keys(repo: Path, keys: list[str]) -> tuple[int, int]:
    target = core.opencode_key_file(repo)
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
    if provider == "opencode":
        if key_path is not None:
            actual = core.read_keys(key_path)
            if len(actual) < expected_keys:
                return False, (f"expected {expected_keys} key(s) in {key_path}, "
                               f"found {len(actual)}")
            return True, (f"healthy on 127.0.0.1:{port} with {len(actual)} "
                          f"OpenCode Console key(s)")
        return True, (f"healthy on 127.0.0.1:{port} — OpenCode Zen anonymous "
                      f"free tier (per-IP quota, no API key)")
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
    """Failure exit only — success is reported by _final_summary().

    (The old SETUP COMPLETE box is gone: run_wizard prints one final
    summary block instead, so there is no second completion panel.)
    """
    if not started_ok:
        CONSOLE.print("\n[red]✗ Setup failed.[/red]")
        log = core.log_file(repo)
        if log.exists():
            CONSOLE.print(f"  Check the proxy log: {log}")


def _prompt_password(prompt: str) -> str:
    """Read the dashboard password visible as the user types.

    Owner requirement: the user must see their own password while typing
    (hidden input caused repeated typos). The value is read in-process
    only — never logged, never placed in argv (dashboard_setup hands it
    to the setup child on stdin). piped stdin in tests behaves the same.
    """
    try:
        return Prompt.ask(prompt, default="")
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
    # Recoverable input errors (mismatch / too short / empty) loop here:
    # show the exact short message, offer skip, and retry until created
    # or the user explicitly declines. Only non-recoverable failures
    # (setup crash, already-exists) leave this section.
    while True:
        try:
            ok, msg = dash.ensure_admin(repo, venv_py, _prompt_password)
        except (EOFError, KeyboardInterrupt):
            result["detail"] = "cancelled"
            return result
        except Exception as e:  # never let dashboard setup break the install
            result["detail"] = f"admin setup failed: {e}"
            CONSOLE.print(f"[red]✘ {result['detail']}[/red]")
            return result
        if ok:
            break
        if msg == "passwords did not match":
            CONSOLE.print("[red]✘ Passwords don't match.[/red]")
        else:
            CONSOLE.print(f"[red]✘ {msg}[/red]")
        try:
            if not Confirm.ask("Try again? (No = skip dashboard admin setup)",
                               default=True):
                result["detail"] = "skipped by user"
                return result
        except (EOFError, KeyboardInterrupt):
            result["detail"] = "skipped by user"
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
    # Brand first: the panel is the first thing the user sees.
    _intro()

    # PORTS second: the user's selection is persisted before the proxy,
    # dashboard or any harness is configured to depend on it.
    proxy_p, dash_p = _ports_section(repo)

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
    elif provider == "opencode":
        selected_model = _pick_opencode_model(repo)
        oc_keys = _collect_opencode_keys(repo)
        if oc_keys:
            _added, _total = _save_opencode_keys(repo, oc_keys)
            CONSOLE.print(f"  [dim]Add more keys anytime: {core.opencode_key_file(repo)}[/dim]")
            expected_keys = len(oc_keys)
            key_path = core.opencode_key_file(repo)
            CONSOLE.print(f"  [green]✓ OpenCode selected[/green] — model "
                          f"[bold]{selected_model}[/bold], Console key saved.")
        else:
            CONSOLE.print(f"  [green]✓ OpenCode selected[/green] — model "
                          f"[bold]{selected_model}[/bold], anonymous free tier.")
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
    elif provider == "opencode":
        if key_path is not None:
            CONSOLE.print(f"  [green]✓[/green] OpenCode active — "
                          f"{expected_keys} Console key(s) loaded")
        else:
            CONSOLE.print("  [green]✓[/green] OpenCode Zen free tier active — "
                          "anonymous key, no API key needed")
    else:
        CONSOLE.print(f"  [green]✓[/green] {expected_keys} API key loaded")

    # ---- Step 4: CLI shim — always ensured, never asked ----
    # npm installs already register `atlas` globally, so the shim would be a
    # duplicate. Every other install gets install-or-update in the
    # background: existing own shim updated if stale, foreign `atlas`
    # left untouched, absent shim installed.
    shim_ok: bool | None = None
    shim_msg = "skipped"
    if os.environ.get("ATLAS_NPM_INSTALL"):
        shim_msg = "skipped (npm provides the atlas command)"
    else:
        _section("CLI")
        shim_ok, shim_msg = _install_cli_shim(repo, osmod)
        shim_style = "[green]✓[/green]" if shim_ok else "[red]✘[/red]"
        CONSOLE.print(f"  {shim_style} {shim_msg}" if shim_ok else f"  {shim_style} {shim_msg}")
        if not shim_ok:
            CONSOLE.print("[yellow]The Atlas proxy is running; only the 'atlas' "
                          "convenience command is unavailable.[/yellow]")
            CONSOLE.print(f"[dim]  Invoke the CLI directly: "
                          f"{core.venv_python(repo)} {repo / 'atlas' / 'bin' / 'atlas'}[/dim]")

    # ---- Step 5: Optional dashboard (onboarding lives entirely here) ----
    _section("DASHBOARD")
    dash_result = _dashboard_section(repo, venv_py)

    # ---- Step 5c: Optional coding-agent picker ----
    configured_agents = _cli_picker_section(repo, venv_py)

    # ---- Step 6: Final summary (actual configured values, one block) ----
    effective_model = _effective_model_label(repo, provider, selected_model)
    _final_summary(repo, provider=provider, model=effective_model,
                   proxy_p=core.proxy_port(repo), dash_p=core.dashboard_port(repo),
                   configured_agents=configured_agents)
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
        print("Flow: bootstrap -> choose provider (Kilo/OpenRouter/NVIDIA/OpenCode) -> "
              "start proxy -> verify -> exit.")
        print("Run interactively; no arguments required.")
        return 0

    repo = core.repo_root()

    # ---- Step 1: Bootstrap (silent; the panel is the first thing shown) ----
    try:
        venv_py = core.bootstrap(repo)
    except RuntimeError as e:
        CONSOLE.print(f"[red]✗ Setup failed while preparing the environment: {e}[/red]")
        return 1

    return run_wizard(repo, venv_py)


if __name__ == "__main__":
    sys.exit(main())
